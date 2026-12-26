"""Statement positions of one filing, rebuilt from its own EDGAR files (no FSDS bulk zip).

``filing_positions`` returns the rows ``opendata.statements`` builds from the SEC Financial
Statement Data Sets (``_read_quarter`` then the ``_extract`` dedup), so they flow through
``statement_rows`` and the concept selection unchanged. Three requests per filing: the folder
``index.json``, ``FilingSummary.xml`` (the rendered R reports) and the ``*_pre.xml`` presentation
linkbase (or the ``.xsd`` that embeds it).

Reproduced from FSDS:

* row shape ``{accn, form, period, filed, accepted, statement, tag, version, plabel, report, line}``;
  ``period``/``filed`` as ``YYYYMMDD``; ``report``/``line`` ints;
* ``report`` is the R-file number of the rendered report (``R4.htm`` -> 4);
* ``line`` is the 1-based position in the depth-first walk of the report's presentation tree
  (children by numeric ``order``), every locator counted, abstracts included (FSDS numbers
  differently, see below);
* ``version`` is ``<prefix>/<year>`` for a standard taxonomy (``us-gaap/2024``, ``srt/2024``,
  ``dei/2024``, ``ifrs/2024``), read from the locator's schema URL, and the accession for an
  extension element;
* ``period`` is the report date rounded to the nearest month end (DERA's "balance sheet date,
  rounded to nearest month-end");
* only ``KEPT_STATEMENTS``, parenthetical reports dropped, one row per ``(accn, statement, tag)``
  keeping the lowest ``(report, line)``, rows ordered by that key.

Approximations, measured in A6 against FSDS ``pre.txt`` on nine real issuers (one to three
filings each, FSDS 2026q1 and 2026q3; ``tests/live/test_positions_parity.py``): every FSDS row
is found on the same statement, report, version and period, and the selection gives the same
values on 100 % of the rows the positions decide:

* FSDS lists only the lines the SEC renderer shows with a value: never an abstract, table, axis,
  member, domain or line-items element, nor a line without a fact in the filing (Oracle's 10-Q
  presents ten such lines). The rows here list every presentation locator, so they hold more
  (+25 % on the measured filings); the extra rows carry no fact of the filing itself;
* FSDS ``line`` does not count the report's root and skips the hidden lines: ``line`` here is the
  FSDS ``line`` + 1 on 96 % of the measured rows, more after hidden lines. Nothing downstream
  selects on ``line``; only the ``(report, line)`` dedup reads it, and ordering is preserved;
* ``stmt`` is DERA's own classification; here it comes from the report names by the ordered
  rules in ``STATEMENT_RULES`` (data, first match wins), and only reports in ``MenuCategory``
  ``Statements`` (or, in old summaries without a menu, whose long name says ``Statement``) count;
* ``plabel`` is the empty string: the label linkbase is not fetched (a fourth, often 1 MB request)
  and nothing downstream reads ``plabel`` beyond storing it;
* ``accepted`` is the UTC wall clock ``FilingRef`` carries, not FSDS's Eastern wall clock, in
  ``sub.txt``'s format with seconds zeroed (``2024-07-30 16:06:00.0``); inert, since
  ``statement_rows`` takes the acceptance time from its ``acceptance`` mapping;
* a filing without ``report_date`` gets ``period = ""``, and ``statement_rows`` drops its rows
  as ``statements_dropped:bad_period`` (the filing borrows positions instead);
* each locator of a presentation tree is expanded once, at its first place in the depth-first
  walk; a locator reached again from another parent is not repeated (bounds the work on
  diamond-shaped or cyclic arcs). A filer reusing one locator for a concept placed twice
  (opening/closing cash) loses the second place, which can shift later ``line`` numbers against
  FSDS. Not observed in A6: the 18 measured linkbases give each place its own locator;
* ``version`` is known only for the taxonomies of ``KNOWN_TAXONOMIES`` (by host and directory);
  any other schema, absolute or relative, is treated as an extension (the accession);
* prohibited arcs (``use="prohibited"``) are ignored rather than applied; a filing's own
  presentation linkbase seldom carries any;
* with several ``*_pre.xml``, the one FilingSummary lists in ``InputFiles`` is used (names matched
  in any case; else the one sharing the stem of a listed ``.xsd``, else the first by name);
* a filing without ``*_pre.xml`` (filer agents such as DFIN embed every linkbase in the schema:
  Microsoft and Oracle since 2025), or whose ``*_pre.xml`` is missing (404) or holds no
  presentation link, is read from its ``.xsd`` files (suffixes in any case; the ones
  ``InputFiles`` lists first, then the others by name), the first one embedding a
  ``presentationLink`` being walked alike. Each extra file tried is one more request; at most
  ``max_schemas`` schemas are tried (default ``MAX_SCHEMAS`` = 4). A malformed file in that
  sequence does not stop it: the next one is read; a 200 answer that is not a file
  (``SecNotAFile``, below) does stop it. A filing where no file carries a presentation
  link counts ``positions:malformed`` when one of them was malformed, else
  ``positions:no_presentation``;
* ``index.json`` names holding ``/`` or ``..`` are dropped: only files of the filing folder
  itself are ever requested;
* a period ending exactly between two month ends rounds to the later one.

Failure mode: a file that is missing (404 or absent from ``index.json``), malformed, or carries a
DOCTYPE gives no positions (``[]``) and one ``positions:<reason>`` count in ``counters``
(``no_index``, ``no_filing_summary``, ``no_statement_reports``, ``no_presentation``, ``malformed``,
``no_rows`` when no statement role is in the linkbase). Network errors other than 404
(``SecUnavailable``, ``SecRefused``, ``SecHttpError``) propagate, and so does ``SecNotAFile`` (a
``SecUnavailable``): a 200 answer that cannot be the file (an empty body, an HTML page, an
``index.json`` that is not EDGAR's folder listing) comes from the SEC or a proxy, never from the
filer, so it is not counted ``malformed`` (2026-12-23 review, rule 3). A caching ``SecGet``
that stored such a body (filing files are fetched with ``max_age_s=None``) must evict
``exc.url``, or every later read of the filing fails the same way.
XML is parsed by expat (the parser ``xml.etree.ElementTree`` uses) into an ``ElementTree``, with
handlers that refuse a DOCTYPE or an entity declaration as soon as expat reports it, whatever the
document's encoding: no entity is ever declared, so none is expanded and nothing external is loaded.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from xml.parsers import expat
from collections import Counter
from datetime import date, timedelta
from urllib.parse import urlsplit

from ..opendata.statements import KEPT_STATEMENTS
from .filings import FilingRef
from .sec import SecGet, SecNotAFile, SecNotFound

INDEX_FILE = "index.json"
SUMMARY_FILE = "FilingSummary.xml"
PRESENTATION_SUFFIX = "_pre.xml"
SCHEMA_SUFFIX = ".xsd"
#: Default ``max_schemas``: the most ``.xsd`` files read for an embedded presentation linkbase
#: after the ``*_pre.xml`` (each one is a request; a filing has one schema, seldom two or three).
MAX_SCHEMAS = 4

#: Ordered ``(statement, pattern)`` rules over a lower-cased report name; first match wins. A
#: combined "income/operations/earnings ... and comprehensive income" statement is IS, an equity
#: statement that also shows comprehensive income is EQ, as FSDS files them.
STATEMENT_RULES: tuple[tuple[str, str], ...] = (
    ("CF", r"cash\s*flows?"),
    ("BS", r"balance\s*sheets?|financial\s*(?:position|condition)|assets\s*and\s*liabilities"
           r"|statements?\s*of\s*condition"),
    ("EQ", r"\bequity\b|\bdeficit\b|\bcapital\b|net\s*assets"),
    ("IS", r"\boperations?\b|\bearnings\b"),
    ("IS", r"\b(?:income|loss(?:es)?|profit)\b.*\bcomprehensive\b"),
    ("CI", r"comprehensive"),
    ("IS", r"\bincome\b|\bloss(?:es)?\b|\bprofit\b"),
)
#: A report name matching one of these is never a statement (detail, table and policy reports).
NOT_STATEMENT = (r"\((?:details?|tables?|polic(?:y|ies))\)", r"\s-\s(?:disclosure|document)\s-\s")
PARENTHETICAL = r"parenthetical"
#: A report named ``"<group> - <statement>"`` is classified on its last segment first (Novo
#: Nordisk's "Income statement and Statement of comprehensive income - Statement of comprehensive
#: income" is CI in FSDS), then on the whole name. Only a spaced hyphen separates (an en dash or an
#: unspaced hyphen leaves the name whole).
SUB_REPORT_SEPARATOR = " - "
#: The last segment decides only when it reads as a statement title itself ("statement(s) of ...",
#: or a name ending in "statement", "balance sheet(s)", "financial position/condition", before any
#: parenthesised remark). A line or topic after an unambiguous title ("Consolidated Statements of
#: Cash Flows - Capital expenditures", "Balance Sheets - X Income Fund") leaves the classification
#: to the whole name, where the order of ``STATEMENT_RULES`` decides, not the head: "Statements of
#: Income - Balance Sheet Data" is BS, the BS rule coming before the IS ones.
STATEMENT_TITLE = (r"\bstatements?\s+of\b"
                   r"|\b(?:statements?|balance\s*sheets?|financial\s*(?:position|condition))"
                   r"\s*(?:\([^)]*\)\s*)*$")
#: Reports taken from FilingSummary: this menu category, or, when a summary has no menu (old
#: filings), a long name like ``"100030 - Statement - BALANCE SHEETS"``.
STATEMENT_MENU = "Statements"
STATEMENT_LONG_NAME = r"^\s*\d+\s*-\s*statement\s*-"
#: Standard taxonomies -> FSDS ``version``: ``(hosts, pattern over the schema URL path, template)``,
#: first match wins. Any other schema (relative, or absolute on another host) is an extension.
_FASB_HOSTS = frozenset({"xbrl.fasb.org", "taxonomies.xbrl.us", "xbrl.us"})
KNOWN_TAXONOMIES: tuple[tuple[frozenset[str], str, str], ...] = (
    # 2009-2010 releases shipped dei inside the us-gaap tree: .../us-gaap/2009/non-gaap/dei-2009-01-31.xsd
    (_FASB_HOSTS, r"^/us-gaap/(?P<year>\d{4})/non-gaap/dei-", "dei/{year}"),
    (_FASB_HOSTS, r"^/(?P<ns>us-gaap|srt)/(?P<year>\d{4})/", "{ns}/{year}"),
    # XBRL US 2008 release: /us-gaap/1.0/elts/us-gaap-2008-03-31.xsd
    (_FASB_HOSTS, r"^/us-gaap/1\.0/.*-(?P<year>\d{4})-\d{2}-\d{2}\.xsd$", "us-gaap/{year}"),
    (frozenset({"xbrl.sec.gov"}), r"^/(?P<ns>[a-z][a-z-]*)/(?P<year>\d{4})/", "{ns}/{year}"),
    (frozenset({"xbrl.ifrs.org"}), r"^/taxonomy/(?P<year>\d{4})-\d{2}-\d{2}/", "ifrs/{year}"),
)

_LINK = "{http://www.xbrl.org/2003/linkbase}"
_XLINK = "{http://www.w3.org/1999/xlink}"
_R_FILE = re.compile(r"^R(\d+)\.(?:htm|xml)$", re.IGNORECASE)


class _Malformed(ValueError):
    pass


def _role_words(role: str) -> str:
    last = role.rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", last)


def classify_report(short_name: str, long_name: str, role: str) -> tuple[str | None, bool]:
    """``(statement, parenthetical)`` of a rendered report: the short name decides, then the long
    name, then the role URI's last segment (each on its part after the last ``" - "`` first when
    that part is a statement title, see ``SUB_REPORT_SEPARATOR`` and ``STATEMENT_TITLE``); ``None``
    when no rule matches or a name is a detail."""
    texts = [t.lower().replace("’", "'") for t in (short_name or "", long_name or "",
                                                        _role_words(role or "")) if t]
    if any(re.search(p, t) for p in NOT_STATEMENT for t in texts):
        return None, False
    parenthetical = any(re.search(PARENTHETICAL, t) for t in texts)
    for text in texts:
        # "<group> - <statement>" (IFRS sub-reports): the last segment decides when it is a title.
        _, sep, last = text.rpartition(SUB_REPORT_SEPARATOR)
        parts = (last, text) if sep and re.search(STATEMENT_TITLE, last.strip()) else (text,)
        for part in parts:
            for statement, pattern in STATEMENT_RULES:
                if re.search(pattern, part):
                    return statement, parenthetical
    return None, False


def _refuse(*_):
    raise _Malformed("DOCTYPE or entity declaration refused")


def _qname(name: str) -> str:
    return "{" + name if "}" in name else name


def _parse_xml(body: bytes) -> ET.Element:
    """An ElementTree built by expat, refusing any DOCTYPE or entity declaration (in any encoding
    expat detects) before anything in it is used."""
    builder = ET.TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    parser.UnparsedEntityDeclHandler = _refuse
    parser.ExternalEntityRefHandler = _refuse
    parser.StartElementHandler = lambda name, attrs: builder.start(
        _qname(name), {_qname(k): v for k, v in attrs.items()})
    parser.EndElementHandler = lambda name: builder.end(_qname(name))
    parser.CharacterDataHandler = builder.data
    parser.buffer_text = True
    try:
        parser.Parse(body, True)
        return builder.close()
    except (expat.ExpatError, LookupError, ValueError, AssertionError) as exc:   # ValueError: unsupported encoding
        raise _Malformed(str(exc)) from exc


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child_text(el: ET.Element, name: str) -> str:
    for child in el:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return ""


def _plain_name(name: str) -> bool:
    """A file name of the filing folder itself: no ``/``, no ``..`` (as ``primary_document_name``)."""
    return bool(name) and "/" not in name and ".." not in name


def _index_names(body: bytes, url: str) -> list[str]:
    """The folder's file names; a name holding ``/`` or ``..`` is dropped, never requested.
    EDGAR writes ``index.json``, never the filer: a body that is not its folder listing is not
    the file (``SecNotAFile``), never a property of the filing."""
    try:
        items = json.loads(body)["directory"]["item"]
        return [i["name"] for i in items if isinstance(i.get("name"), str) and _plain_name(i["name"])]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SecNotAFile(url, f"index.json is not EDGAR's folder listing: {exc}") from exc


#: How much of a body is read to tell a page from a filing file.
SNIFF_BYTES = 2048
_HTML_TAG = re.compile(rb"<(?:!doctype\s+html|html|head|body)[\s>/]")
_LEADING = re.compile(rb"\s*(?:<\?.*?\?>|<!--.*?-->)", re.S)  # an XML prolog or a comment


def _not_the_file(body: bytes, *, xml: bool) -> str | None:
    """Why a 200 body cannot be a filing file, else ``None``: empty, an HTML page (its first tag,
    after any XML prolog and comments, is ``html``, ``head``, ``body`` or an HTML doctype; read
    in the first :data:`SNIFF_BYTES`, UTF-8 or UTF-16), or, for an XML file, a body that does
    not start with ``<`` (plain text, JSON, compressed bytes). HTML words further in (a comment,
    CDATA or XHTML in a schema's documentation) never count. XML that starts as XML but does not
    parse (a truncated file) is not caught here: that stays ``positions:malformed``."""
    head = body[:SNIFF_BYTES]
    for bom in (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"):
        if head.startswith(bom):
            head = head[len(bom):]
            break
    head = head.replace(b"\x00", b"").lstrip().lower()  # UTF-16 read as ASCII, for the sniff only
    if not head:
        return "empty body"
    at = 0
    while m := _LEADING.match(head, at):
        at = m.end()
    if _HTML_TAG.match(head[at:].lstrip()):
        return "an HTML page"
    if xml and not head.startswith(b"<"):
        return "not XML"
    return None


def _statement_reports(body: bytes) -> tuple[list[tuple[str, int, str]], list[str]]:
    """``(role, report number, statement)`` of the summary's kept, non-parenthetical statements,
    and the summary's ``InputFiles`` names."""
    root = _parse_xml(body)
    if _local(root.tag) != "FilingSummary":
        raise _Malformed("FilingSummary.xml: unexpected root")
    inputs = [(el.text or "").strip() for el in root.iter()
              if _local(el.tag) == "File" and (el.text or "").strip()]
    out = []
    for report in root.iter():
        if _local(report.tag) != "Report":
            continue
        menu, long_name = _child_text(report, "MenuCategory"), _child_text(report, "LongName")
        if menu != STATEMENT_MENU and (menu or not re.search(STATEMENT_LONG_NAME, long_name, re.I)):
            continue
        role = _child_text(report, "Role")
        statement, parenthetical = classify_report(_child_text(report, "ShortName"), long_name, role)
        if statement not in KEPT_STATEMENTS or parenthetical or not role:
            continue
        number = _report_number(report)
        if number is not None:
            out.append((role, number, statement))
    return out, inputs


def _report_number(report: ET.Element) -> int | None:
    m = _R_FILE.match(_child_text(report, "HtmlFileName"))
    if m:
        return int(m.group(1))
    position = _child_text(report, "Position")
    if not position.isdigit():
        return None
    try:
        return int(position)
    except ValueError as exc:  # a digit int() refuses, such as "²"
        raise _Malformed(f"FilingSummary.xml: report position {position!r}") from exc


def _tag_version(href: str, accession: str) -> tuple[str, str] | None:
    """``(tag, version)`` of a locator href; None when the href names no element."""
    schema, _, fragment = href.partition("#")
    if not fragment:
        return None
    tag = fragment.split("_", 1)[1] if "_" in fragment else fragment
    try:
        parts = urlsplit(schema)
    except ValueError as exc:  # e.g. an unbalanced IPv6 bracket
        raise _Malformed(f"locator href {href!r}: {exc}") from exc
    if parts.scheme in ("http", "https"):
        host = (parts.hostname or "").lower()
        for hosts, pattern, template in KNOWN_TAXONOMIES:
            m = re.match(pattern, parts.path) if host in hosts else None
            if m:
                return tag, template.format(**m.groupdict())
    return tag, accession


def _order(arc: ET.Element) -> float:
    try:
        return float(arc.get("order", "1"))
    except ValueError:
        return 1.0


def _walk(link: ET.Element) -> list[str]:
    """Locator hrefs of one presentation link in depth-first order (children by ``order``).

    Each locator label is emitted once, at its first place in the walk. A filer can reuse one
    locator for the same concept placed twice (opening and closing cash in a cash flow statement);
    its second place is then skipped, which can shift the ``line`` of everything after it against
    FSDS. Known approximation, not observed on the A6 real filings."""
    hrefs: dict[str, str] = {}
    labels: list[str] = []
    children: dict[str, list[tuple[float, int, str]]] = {}
    targets: set[str] = set()
    for i, el in enumerate(link):
        name = _local(el.tag)
        if name == "loc":
            label, href = el.get(f"{_XLINK}label"), el.get(f"{_XLINK}href")
            if label and href and label not in hrefs:
                hrefs[label] = href
                labels.append(label)
        elif name == "presentationArc" and el.get("use") != "prohibited":
            src, dst = el.get(f"{_XLINK}from"), el.get(f"{_XLINK}to")
            if src and dst:
                children.setdefault(src, []).append((_order(el), i, dst))
                targets.add(dst)
    out: list[str] = []
    seen: set[str] = set()
    for root in labels:
        if root in targets:
            continue
        stack = [root]   # iterative preorder: no recursion limit on deep chains
        while stack:
            label = stack.pop()
            if label in seen or label not in hrefs:
                continue
            seen.add(label)
            out.append(hrefs[label])
            stack.extend(child for _, _, child in sorted(children.get(label, ()), reverse=True))
    return out


def _presentation_hrefs(body: bytes, roles: set[str]) -> tuple[dict[str, list[str]], bool]:
    """Hrefs of the statement roles' presentation links, and whether the document has any
    presentation link. Reads a linkbase, or a schema embedding its linkbases in its appinfo."""
    root = _parse_xml(body)
    if _local(root.tag) not in ("linkbase", "schema"):
        raise _Malformed("presentation linkbase: unexpected root")
    out: dict[str, list[str]] = {}
    found = False
    for link in root.iter(f"{_LINK}presentationLink"):
        found = True
        role = link.get(f"{_XLINK}role")
        if role in roles:
            out.setdefault(role, []).extend(_walk(link))
    return out, found


def _month_end(d: date) -> date:
    first_of_next = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return first_of_next - timedelta(days=1)


def fsds_period(d: date | None) -> str:
    """The report date rounded to the nearest month end, as ``YYYYMMDD`` ('' when unknown)."""
    if d is None:
        return ""
    later, earlier = _month_end(d), d.replace(day=1) - timedelta(days=1)
    return (earlier if (d - earlier) < (later - d) else later).strftime("%Y%m%d")


def _has_suffix(name: str, suffix: str) -> bool:
    return name.lower().endswith(suffix)


def _stem(name: str, suffix: str) -> str:
    return name[:-len(suffix)]


def _presentation_name(names: list[str], inputs: list[str]) -> str | None:
    """The filing's presentation linkbase: the one FilingSummary rendered from, else the one
    sharing the stem of a rendered schema, else the first by name."""
    candidates = sorted(n for n in names if _has_suffix(n, PRESENTATION_SUFFIX))
    by_stem = {_stem(n, PRESENTATION_SUFFIX).lower(): n for n in candidates}
    by_name = {n.lower(): n for n in reversed(candidates)}  # first by name on a case clash
    for n in inputs:
        if n.lower() in by_name:
            return by_name[n.lower()]
    for n in inputs:
        if _has_suffix(n, SCHEMA_SUFFIX) and _stem(n, SCHEMA_SUFFIX).lower() in by_stem:
            return by_stem[_stem(n, SCHEMA_SUFFIX).lower()]
    return candidates[0] if candidates else None


def _schema_names(names: list[str], inputs: list[str]) -> list[str]:
    """The filing's schemas (suffix in any case), in the order they are tried for embedded
    presentation links: the ones FilingSummary rendered from (names matched in any case), then
    the others by name."""
    candidates = sorted(n for n in names if _has_suffix(n, SCHEMA_SUFFIX))
    rendered = {n.lower() for n in inputs}
    listed = [n for n in candidates if n.lower() in rendered]
    return listed + [n for n in candidates if n not in listed]


def _presentation_documents(names: list[str], inputs: list[str], max_schemas: int) -> list[str]:
    """Files to read for the presentation, in order, until one carries a presentation link: the
    ``*_pre.xml`` (see ``_presentation_name``), then at most ``max_schemas`` schemas
    (``_schema_names``)."""
    pre = _presentation_name(names, inputs)
    return ([pre] if pre else []) + _schema_names(names, inputs)[:max_schemas]


def _fetch(sec: SecGet, url: str, *, xml: bool = True) -> bytes | None:
    """The file's bytes; ``None`` for a 404. A 200 body that cannot be the file raises
    ``SecNotAFile`` (see :func:`_not_the_file`)."""
    try:
        body = sec.get_bytes(url, max_age_s=None)
    except SecNotFound:
        return None
    why = _not_the_file(body, xml=xml)
    if why:
        raise SecNotAFile(url, why)
    return body


def filing_positions(ref: FilingRef, sec: SecGet, *, counters: Counter | None = None,
                     max_schemas: int = MAX_SCHEMAS) -> list[dict]:
    """FSDS-shaped statement rows of one filing (see the module docstring); ``[]`` with one
    ``positions:<reason>`` count when its files are missing or malformed; ``SecNotAFile`` when
    the SEC answers 200 with a body that is not the file. ``max_schemas`` bounds
    the ``.xsd`` files read for an embedded presentation linkbase (default :data:`MAX_SCHEMAS`)."""
    if max_schemas < 0:
        raise ValueError("max_schemas must be >= 0")
    counters = counters if counters is not None else Counter()
    base = ref.url.rstrip("/")
    try:
        index_url = f"{base}/{INDEX_FILE}"
        index = _fetch(sec, index_url, xml=False)
        if index is None:
            counters["positions:no_index"] += 1
            return []
        names = _index_names(index, index_url)
        summary = _fetch(sec, f"{base}/{SUMMARY_FILE}") if SUMMARY_FILE in names else None
        if summary is None:
            counters["positions:no_filing_summary"] += 1
            return []
        reports, inputs = _statement_reports(summary)
        if not reports:
            counters["positions:no_statement_reports"] += 1
            return []
        roles = {role for role, _, _ in reports}
        hrefs, malformed = None, False
        for name in _presentation_documents(names, inputs, max_schemas):
            body = _fetch(sec, f"{base}/{name}")
            if body is None:
                continue
            try:
                found, has_links = _presentation_hrefs(body, roles)
            except _Malformed:  # a later document may still carry the presentation
                malformed = True
                continue
            if has_links:
                hrefs = found
                break
        if hrefs is None:
            counters["positions:malformed" if malformed else "positions:no_presentation"] += 1
            return []
        return _rows(ref, reports, hrefs, counters)
    except _Malformed:
        counters["positions:malformed"] += 1
        return []


def _rows(ref: FilingRef, reports: list[tuple[str, int, str]], hrefs: dict[str, list[str]],
          counters: Counter) -> list[dict]:
    """The rows of the statement reports from their presentation hrefs (raises ``_Malformed``
    on a locator URL ``urlsplit`` refuses)."""
    submission = {"accn": ref.accession, "form": ref.form, "period": fsds_period(ref.report_date),
                  "filed": ref.filed.strftime("%Y%m%d") if ref.filed else "",
                  "accepted": ref.accepted.strftime("%Y-%m-%d %H:%M:00.0") if ref.accepted else ""}
    kept: dict[tuple[str, str, str], dict] = {}
    for role, number, statement in reports:
        for line, href in enumerate(hrefs.get(role, ()), 1):
            parsed = _tag_version(href, ref.accession)
            if parsed is None:
                continue
            tag, version = parsed
            key = (ref.accession, statement, tag)
            if key not in kept or (number, line) < (kept[key]["report"], kept[key]["line"]):
                kept[key] = {**submission, "statement": statement, "tag": tag, "version": version,
                             "plabel": "", "report": number, "line": line}
    if not kept:
        counters["positions:no_rows"] += 1
    return [kept[k] for k in sorted(kept)]
