"""Select the text documents of a filing from its ``<accession>-index.htm`` page.

The index page is the one source of per-document types (``index.json`` has none, and the
``.hdr.sgml`` header lists no documents). Filings before 2001 are served with every Document
link empty: their documents are then read from the complete submission ``.txt``.
"""
from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from ..http import Fetcher
from ..live.documents import _cell_text
from ..submission import parse_submission


class FilingIndexError(ValueError):
    """The filing has no text document, in its index page nor in its complete submission."""


@dataclass(frozen=True)
class SourceDoc:
    name: str  # file name; "" when the index page gives no link (pre-2001 filings)
    type: str  # EDGAR document type: "10-K", "EX-13", ...
    description: str
    url: str  # absolute; "" when there is no name
    sequence: int  # 0 when the index page gives none
    #: Bytes from the index page's Size column; None when absent. Not part of equality.
    size: int | None = field(default=None, compare=False)


#: Document names that are never text documents to convert (matched on the lowercase name):
#: XBRL rendering pages ``R<n>.htm``, ``FilingSummary``, the ``-index`` pages, and the
#: ``.xml .xsd .jpg .gif .png .pdf .zip .xlsx .css .js`` files. Types ``EX-101.*`` and ``GRAPHIC``
#: are excluded as well (see :data:`EXCLUDED_TYPE_PATTERNS`).
EXCLUDED_NAME_PATTERNS: tuple[str, ...] = (
    r"r\d+\.htm", r".*filingsummary.*", r".*-index.*",
    r".*\.xml", r".*\.xsd", r".*\.jpg", r".*\.gif", r".*\.png", r".*\.pdf", r".*\.zip",
    r".*\.xlsx", r".*\.css", r".*\.js")
EXCLUDED_TYPE_PATTERNS: tuple[str, ...] = (r"ex-101(\..*)?", r"graphic")

_EXCLUDED_NAME = re.compile("|".join(f"(?:{p})" for p in EXCLUDED_NAME_PATTERNS))
_EXCLUDED_TYPE = re.compile("|".join(f"(?:{p})" for p in EXCLUDED_TYPE_PATTERNS))


def _int(text: str) -> int:
    return int(text) if text.isdigit() else 0


def _size(text: str) -> int | None:
    return int(text) if text.isdigit() else None


_IX_VIEWER = "/ix?doc="


def _href_name(href: str | None, folder: str) -> str:
    """The file name an index link points at, when it points inside ``folder`` (the filing
    folder's path); "" otherwise. iXBRL links go through the viewer (``/ix?doc=<path>``)."""
    if not href:
        return ""
    path = href.removeprefix(_IX_VIEWER)
    path = urlsplit(path).path
    head, _, name = path.rpartition("/")
    return name if head.rstrip("/") == folder and name else ""


def _cell(cells, cols: dict[str, int], key: str) -> str:
    return _cell_text(cells[cols[key]]) if key in cols and len(cells) > cols[key] else ""


def parse_index_page(html: str, *, base_url: str) -> list[SourceDoc]:
    """The rows of every ``tableFile`` table with Document and Type columns ("Document Format
    Files" and "Data Files"; columns found by their header text), excluded rows included, in
    page order, with the Size column when the page has one. ``base_url`` is the filing folder.
    A document's name is the file its link points at inside that folder (the ``/ix?doc=``
    viewer prefix removed), else the link text."""
    soup = BeautifulSoup(html, "html.parser")
    base = base_url.rstrip("/")
    folder = urlsplit(base).path.rstrip("/")
    out: list[SourceDoc] = []
    for table in soup.find_all("table", class_="tableFile"):
        rows = table.find_all("tr")
        if not rows:
            continue
        header = [_cell_text(c).lower() for c in rows[0].find_all(["th", "td"])]
        if "document" not in header or "type" not in header:
            continue
        cols = {h: header.index(h) for h in ("seq", "description", "document", "type", "size")
                if h in header}
        for row in rows[1:]:
            cells = row.find_all("td")
            if len(cells) <= max(cols["document"], cols["type"]):
                continue
            link = cells[cols["document"]].find("a")
            # The href names the file; the link text may not (AT&T 10-K
            # 0000732717-01-000019 shows "0001.htm" for "0000732717-01-000019-0001.htm").
            name = (_href_name(link.get("href"), folder) or _cell_text(link)) \
                if link is not None else ""
            if "/" in name or ".." in name:
                name = ""
            out.append(SourceDoc(name=name, type=_cell(cells, cols, "type"),
                                 description=_cell(cells, cols, "description"),
                                 url=f"{base}/{name}" if name else "",
                                 sequence=_int(_cell(cells, cols, "seq")),
                                 size=_size(_cell(cells, cols, "size"))))
    return out


def _is_text(doc: SourceDoc, extensions: tuple[str, ...]) -> bool:
    name = doc.name.lower()
    return bool(name and doc.type and name.endswith(extensions)
                and not _EXCLUDED_NAME.fullmatch(name) and not _EXCLUDED_TYPE.fullmatch(doc.type.lower()))


def needs_complete_submission(docs: list[SourceDoc]) -> bool:
    """True when a text row (typed, not an excluded type) has no document name: old filings,
    whose documents are read from the complete submission."""
    return any(not d.name and d.type and not _EXCLUDED_TYPE.fullmatch(d.type.lower()) for d in docs)


def text_documents(docs: list[SourceDoc], *, primary_type: str,
                   extensions: tuple[str, ...] = (".htm", ".html", ".txt"),
                   accession: str = "") -> list[SourceDoc]:
    """The primary document (``type == primary_type``, lowest sequence) first, then the other
    text documents in sequence order. ``extensions`` are the accepted file suffixes;
    ``accession`` only names the filing in the error. Raises :class:`FilingIndexError` when no
    document qualifies and the index is not an old one (see :func:`needs_complete_submission`)."""
    kept = sorted((d for d in docs if _is_text(d, extensions)), key=lambda d: d.sequence)
    primary = [d for d in kept if d.type.upper() == primary_type.upper()][:1]
    out = primary + [d for d in kept if d not in primary]
    if not out and not needs_complete_submission(docs):
        raise FilingIndexError(f"no text document in the index of filing {accession or '?'}")
    return out


def decode_response(resp) -> tuple[str, str]:
    """A text response decoded with the fetcher's charset rule (``Fetcher._decode``), and the
    charset it was decoded with (``resp.encoding``; UTF-8 when unset, or when it names no codec
    Python knows: ``requests`` then decodes as UTF-8 too, and :func:`part_bytes` must not raise
    ``LookupError``)."""
    text = Fetcher._decode(resp)
    encoding = resp.encoding or "utf-8"
    try:
        codecs.lookup(encoding)
    except LookupError:
        encoding = "utf-8"
    return text, encoding


def part_bytes(text: str, encoding: str) -> bytes:
    """A split part's bytes: its decoded text encoded back with the charset the complete
    submission was decoded with, i.e. the part's original bytes (ISO-8859-1 round-trips any
    byte). Characters the charset cannot hold (U+FFFD of a lossy decode) become ``?``: the
    conversion counts the U+FFFD of the decoded text, so such a part is refused, never hidden."""
    return text.encode(encoding, errors="replace")


def sgml_texts(submission: str, *, accession: str = "") -> list[tuple[SourceDoc, str]]:
    """The documents of a complete submission ``.txt`` with their decoded text. ``name`` is
    ``<FILENAME>`` or ``doc<sequence>.txt``; ``url`` is empty. Raises :class:`FilingIndexError`
    when the submission holds no document."""
    out = []
    for position, d in enumerate(parse_submission(submission), start=1):
        sequence = _int(d.sequence) or position
        out.append((SourceDoc(name=d.filename or f"doc{sequence}.txt", type=d.type,
                              description=d.description, url="", sequence=sequence), d.text))
    if not out:
        raise FilingIndexError(f"no document in the complete submission of filing {accession or '?'}")
    return out


def sgml_documents(submission: str, *, accession: str = "",
                   encoding: str = "utf-8") -> list[tuple[SourceDoc, bytes]]:
    """The documents of a complete submission ``.txt`` (see :func:`sgml_texts`) with their
    bodies as bytes in ``encoding``: pass the charset ``submission`` was decoded with to get
    each part's original bytes (:func:`part_bytes`)."""
    return [(d, part_bytes(text, encoding))
            for d, text in sgml_texts(submission, accession=accession)]
