"""``filings-markdown``: build each filing's Markdown and sections sidecar from EDGAR.

For every selected record of the issuers' manifests (A1 by default), in order:

1. skip it when ``markdown_path``, ``markdown_sha256``, ``sections_path`` and
   ``sections_sha256`` are set and both files on disk hash to their stored values (zero
   requests);
2. in a dry run, count it ``would_convert`` and fetch nothing (not even the submissions JSON);
3. read the issuer's acceptance times (one submissions-JSON call per issuer, cached for the
   run); an accession absent from it is an error and nothing is fetched for it;
4. fetch its ``<accession>-index.htm`` and its text documents (pre-2001 filings: the complete
   submission ``.txt``, split into its documents; a document whose body is HTML is converted
   as HTML). A primary HTML document (or a row typed as the form) whose index Size is over
   ``Config.max_html_bytes`` refuses the filing before any document is downloaded; such an exhibit is not downloaded;
5. convert each document. Any refusal of the primary, or of another row typed as the
   filing's form (a primary split over several rows), refuses the filing (``refused[reason]``):
   nothing is written and the run goes on. An exhibit refused for one of
   :data:`EXHIBIT_SKIP_REASONS` (``empty``, ``too_large``, ``low_word_ratio``,
   ``replacement_chars``) is left out and the filing converted without it: its ``sources``
   entry says ``kept: "skipped"`` with that ``reason`` (and ``ratio`` / ``replacement_chars``
   when measured), the sidecar lists it under ``conversion.skipped``, and the run counts it
   (``exhibits_skipped[reason]``). Two floors refuse the filing all the same: an exhibit of
   ``Config.exhibit_refuse_types`` failing one of :data:`CONVERSION_FAILURES`, and left-out
   exhibits holding more than ``Config.max_exhibit_loss_share`` of the filing
   (``exhibit_loss``, :func:`_exhibit_loss_share`);
6. assemble the Markdown and the sidecar (with ``accepted_at``) and write ``<doc_id>.md`` and
   ``<doc_id>.sections.json`` atomically and durably (fsync) under the record's raw dir;
7. set the record's pointers and both hashes (always together), ``accepted_at`` and the
   ``sources`` inventory, and save the manifest (once per filing, so an interrupted run keeps
   every filing saved before it).

Errors and refusals are appended to the error trail as they happen. The run stops after
``Config.filings_md_max_consecutive_errors`` errors in a row (``MarkdownReport.aborted``).
The original document bytes are never written to disk; their sha256 and size are kept in the
sidecar and in the manifest's ``sources`` inventory.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import requests

from ..config import MAX_FILINGS_MD_WORKERS, Config, normalize_cik
from ..http import Fetcher
from ..live.documents import _html_converter
from ..models import FilingRecord, index_url
from ..storage import ManifestUnreadable, Storage, _atomic_write_text, text_sha256
from ..taxonomy import FormType
from .accepted import acceptance_datetimes
from .assemble import assemble_filing, filing_title
from .convert import (
    ConversionRefused,
    convert_document,
    looks_like_html,
    unwrap_edgar_document,
    unwrap_edgar_html,
)
from .index import (
    FilingIndexError,
    SourceDoc,
    decode_response,
    needs_complete_submission,
    parse_index_page,
    part_bytes,
    sgml_texts,
    text_documents,
)

log = logging.getLogger(__name__)

#: The error-trail ``source`` of a fetch or parse error (charged to the SEC row of the report).
TRAIL_SOURCE = "filings-markdown"
#: The error-trail ``source`` of a refusal: the corpus's own decision, a local source
#: (``source_codes.LOCAL_SOURCES``) counted as a local refusal of the run.
REFUSAL_SOURCE = "filings_md"

#: Refusal reasons that leave an exhibit out instead of refusing its filing.
EXHIBIT_SKIP_REASONS = ("empty", "too_large", "low_word_ratio", "replacement_chars")
#: The conversion failures: the reasons ``only_skipped_exhibits`` retries (an empty exhibit
#: stays empty), and those for which an exhibit of ``Config.exhibit_refuse_types`` refuses its
#: filing (an empty one is left out, as before 0.6.1).
CONVERSION_FAILURES = ("too_large", "low_word_ratio", "replacement_chars")
RETRIED_SKIP_REASONS = CONVERSION_FAILURES

_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
_HTML_SUFFIXES = (".htm", ".html")
_POOL_DEFAULT = 10  # requests' connections kept per host

#: The fetcher's own charset rule for text bodies (declared charset, else strict UTF-8, ...).
_decode_text = Fetcher._decode


@dataclass
class MarkdownReport:
    """Aggregate outcome of a ``filings-markdown`` run.

    ``refused`` maps a reason (``too_large``, ``low_word_ratio``, ``replacement_chars``,
    ``empty``, ``no_primary``, ``exhibit_loss``) to the number of filings refused for it; ``refused_items`` names them.
    ``exhibits_skipped`` maps a reason (:data:`EXHIBIT_SKIP_REASONS`) to the number of exhibits
    left out of the filings written; ``exhibits_skipped_items`` names each (``doc_id``,
    ``name``, ``reason``), and each gets a warning row in the error trail
    (``status: "exhibit_skipped"``). ``requests`` counts
    every HTTP request this run sent through its fetcher (index pages, documents, complete
    submissions, submissions JSON pages; a transient failure the fetcher retried counts once)
    and ``bytes_fetched`` the bytes of their bodies; ``markdown_bytes`` the Markdown written.
    ``aborted`` says why the run stopped early (None when it walked the whole selection);
    ``trail_write_failures`` counts error-trail rows that could not be appended.
    ``no_items`` counts the filings written whose Markdown has no Item section (an
    unrecognised layout: the RAG gets ``Other`` sections only), ``no_items_items`` names them;
    ``left_by_limit`` counts the filings ``--limit`` left for a later run.
    ``workers`` is the run's number of workers, ``wall_seconds`` its wall-clock time.
    ``empty_manifests`` counts the issuers whose manifest file is empty (skipped, named in
    ``empty_manifest_ciks``); a manifest that does not parse is an error of its issuer
    (``errors``, ``manifest_errors``), never read as "no record".
    """

    converted: int = 0
    skipped: int = 0
    would_convert: int = 0
    refused: dict[str, int] = field(default_factory=dict)
    exhibits_skipped: dict[str, int] = field(default_factory=dict)
    exhibits_skipped_items: list[dict] = field(default_factory=list)
    errors: int = 0
    requests: int = 0
    bytes_fetched: int = 0
    markdown_bytes: int = 0
    error_items: list[dict] = field(default_factory=list)
    refused_items: list[dict] = field(default_factory=list)
    aborted: str | None = None
    trail_write_failures: int = 0
    no_items: int = 0
    no_items_items: list[str] = field(default_factory=list)
    left_by_limit: int = 0
    empty_manifests: int = 0
    empty_manifest_ciks: list[str] = field(default_factory=list)
    manifest_errors: int = 0
    workers: int = 1
    wall_seconds: float = 0.0

    @property
    def refused_total(self) -> int:
        return sum(self.refused.values())


class RunInterrupted(Exception):
    """The run was interrupted twice (Ctrl-C while it was writing the in-flight filings): no
    further request is sent; a worker's filing ends with this error, and is not written."""


class _CountingFetcher:
    """Every request of the run goes through ``get``: counted, and its body size summed, under
    a lock (the workers share it; the report's other counters are the main thread's). After
    :meth:`stop_requests`, ``get`` raises :class:`RunInterrupted` instead of sending."""

    def __init__(self, inner, report: MarkdownReport):
        self._inner = inner
        self._report = report
        self._lock = threading.Lock()
        self._stopped = threading.Event()

    def stop_requests(self) -> None:
        self._stopped.set()

    def get(self, url: str, **kw):
        if self._stopped.is_set():
            raise RunInterrupted(f"the run was interrupted: {url} not requested")
        with self._lock:
            self._report.requests += 1  # before the call: a failed request was still sent
        resp = self._inner.get(url, **kw)
        with self._lock:
            self._report.bytes_fetched += len(resp.content)
        return resp

    def get_text(self, url: str, **kw) -> str:
        return _decode_text(self.get(url, **kw))

    def get_json(self, url: str, **kw):
        return self.get(url, **kw).json()


def _sec_bucket(url: str) -> str:
    """The throttle bucket of ``url``: ``sec.gov`` for any SEC host, else its host."""
    host = urlsplit(url).netloc.lower()
    return "sec.gov" if host == "sec.gov" or host.endswith(".sec.gov") else host


def sec_run_fetcher(config: Config, *, workers: int = 1) -> Fetcher:
    """The fetcher a ``filings-markdown`` run builds when given none: one for all workers
    (``thread_safe``: the spacing of ``Config.requests_per_second`` holds across threads, so the
    run keeps one SEC budget and one User-Agent), with a connection pool as large as the
    workers. Every ``*.sec.gov`` host is one bucket (:func:`_sec_bucket`): the SEC's limit is per
    requester, so ``www.sec.gov`` documents and ``data.sec.gov`` submissions JSON share the
    budget instead of each having its own. The workers share its one ``requests.Session``
    (urllib3's connection pool is thread-safe; ``requests`` does not promise more, and the run
    only sends GETs on it). A caller passing its own fetcher to :func:`markdown_universe` with
    several workers should build it so (``thread_safe=True``, the ``*.sec.gov`` bucket)."""
    fetcher = Fetcher(config, thread_safe=True, throttle_key=_sec_bucket)
    session = getattr(fetcher, "session", None)
    if workers > _POOL_DEFAULT and session is not None:  # else urllib3 drops connections
        adapter = requests.adapters.HTTPAdapter(pool_maxsize=workers)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
    return fetcher


class _NamedError(Exception):
    """A known per-filing condition (absent accession, empty index page, bad accession): an
    error of that filing, never a sign the run should stop."""


def _counts_toward_abort(exc: BaseException) -> bool:
    """Network/HTTP failures (after the fetcher's retries) and unexpected exceptions count
    toward ``Config.filings_md_max_consecutive_errors``; a 404 (one missing document) and a
    :class:`_NamedError` do not."""
    if isinstance(exc, _NamedError):
        return False
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) != 404


class _Refused(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


class _DocumentFailed(Exception):
    """An unexpected exception while converting one document: the trail names the document
    (``url``, and its name before the message), not only the filing's index page."""

    def __init__(self, doc: SourceDoc, cause: BaseException):
        super().__init__(f"{doc.name}: {type(cause).__name__}: {cause}")
        self.doc = doc
        self.cause = cause


@dataclass
class _Doc:
    source: SourceDoc
    data: bytes  # the inventoried bytes (sha256, size)
    kind: str | None  # convert_document's kind: None = by the name's suffix
    text: str | None = None  # decoded text (the fetcher's charset rule): of a text document, or
    # the text an HTML body was encoded back from
    html: bytes | None = None  # bytes converted as HTML when not ``data`` (a body past
    # EDGAR's per-document wrapper)


def _in_years(rec: FilingRecord, year_min: int | None, year_max: int | None) -> bool:
    y = rec.year
    if year_min is not None and (y is None or y < year_min):
        return False
    return not (year_max is not None and (y is None or y > year_max))


def _paths(storage: Storage, rec: FilingRecord) -> tuple[Path, Path]:
    raw_dir = storage.raw_dir_for(rec)
    return raw_dir / f"{rec.doc_id}.md", raw_dir / f"{rec.doc_id}.sections.json"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _up_to_date(config: Config, rec: FilingRecord) -> bool:
    """The record's Markdown and sidecar are on disk and hash to their stored values."""
    pairs = ((rec.markdown_path, rec.markdown_sha256), (rec.sections_path, rec.sections_sha256))
    for rel, expected in pairs:
        if not (rel and expected):
            return False
        path = config.data_dir / rel
        if not path.is_file() or _file_sha256(path) != expected:
            return False
    return True


def _ordered(docs: list[SourceDoc], rec: FilingRecord) -> list[SourceDoc]:
    """The text documents, primary first: the row typed as the record's own form, else the
    lowest-sequence text document (``text_documents`` sorts by sequence). Raises
    :class:`_Refused` ``no_primary`` when there is none."""
    try:
        out = text_documents(docs, primary_type=rec.sec_form, accession=rec.accession)
    except FilingIndexError as exc:
        raise _Refused("no_primary", str(exc)) from None
    if not out:
        raise _Refused("no_primary", f"no text document in filing {rec.accession}")
    return out


def _is_exhibit(position: int, doc: SourceDoc, rec: FilingRecord) -> bool:
    """A document is an exhibit when it is not the primary (``position > 0`` in
    :func:`_ordered`) and its row is not typed as the record's own form: a primary document
    split over several rows typed ``10-K`` refuses the filing on failure, as its first row does.
    Types and forms compare as EDGAR writes them (``10-K405``, ``10-K/A``), trimmed, any case."""
    return position > 0 and doc.type.strip().upper() != rec.sec_form.strip().upper()


def _type_matches(doc_type: str, prefixes: Sequence[str]) -> bool:
    """``doc_type`` matches one of ``prefixes`` (upper case, ending alphanumeric): equal to it,
    or starting with it followed by anything but a digit (``EX-10`` matches ``EX-10.1``,
    ``EX-10A``, ``EX-10(a)``, never ``EX-101.*``; ``EX-13`` not ``EX-130``), any case."""
    t = doc_type.strip().upper()
    return any(t == p or (t.startswith(p) and not t[len(p)].isdigit()) for p in prefixes)


def _of_refuse_type(doc: SourceDoc, config: Config) -> bool:
    """The document's type matches ``Config.exhibit_refuse_types`` (:func:`_type_matches`)."""
    return _type_matches(doc.type, config.exhibit_refuse_types)


def _left_out_on_failure(position: int, doc: SourceDoc, rec: FilingRecord, config: Config,
                         reason: str) -> bool:
    """An exhibit (:func:`_is_exhibit`) refused for one of :data:`EXHIBIT_SKIP_REASONS` is left
    out, unless it is of a refuse type and the reason is one of :data:`CONVERSION_FAILURES`.
    An empty document after the first is left out whatever its type (nothing is lost, even
    from a row typed as the form). Any other refusal refuses the filing."""
    if position > 0 and reason == "empty":
        return True
    if not _is_exhibit(position, doc, rec) or reason not in EXHIBIT_SKIP_REASONS:
        return False
    return reason not in CONVERSION_FAILURES or not _of_refuse_type(doc, config)


def _refusal_note(doc: SourceDoc, position: int, rec: FilingRecord) -> str:
    """Why a non-primary document's failure refuses its filing (empty for the primary)."""
    if position == 0:
        return ""
    if not _is_exhibit(position, doc, rec):
        return f" (typed {doc.type}, the filing's form)"
    return f" ({doc.type}: Config.exhibit_refuse_types)"


def _source_row(doc: SourceDoc, *, kept: bool, data: bytes | None, size: int | None) -> dict:
    """One ``sources`` entry. ``data`` are the fetched bytes (None when not fetched): they give
    ``sha256`` and ``bytes``; otherwise ``bytes`` is ``size`` (the index Size column)."""
    return {"seq": doc.sequence, "type": doc.type, "name": doc.name, "url": doc.url,
            "sha256": hashlib.sha256(data).hexdigest() if data is not None else None,
            "bytes": len(data) if data is not None else size,
            "kept": "markdown" if kept else "skipped", "reason": None}


def _fetch(rec: FilingRecord, fetcher: _CountingFetcher, config: Config,
           notes: dict | None = None) -> tuple[list[_Doc], list[dict]]:
    """The filing's text documents with their bytes (primary first), and the inventory.
    ``notes`` gets the message of each exhibit left out, by ``(seq, name)``."""
    url = index_url(rec.cik, rec.accession)
    if url is None:
        raise _NamedError(f"not an EDGAR accession: {rec.accession!r}")
    base = url.rsplit("/", 1)[0]
    rows = parse_index_page(fetcher.get_text(url), base_url=base)
    if not rows:
        raise _NamedError(f"the index page lists no document: {url}")
    if not needs_complete_submission(rows):
        chosen = _ordered(rows, rec)
        too_large = {}
        for position, d in enumerate(chosen):  # decided before anything is downloaded
            if d.name.lower().endswith(_HTML_SUFFIXES) and d.size is not None \
                    and d.size > config.max_html_bytes:
                message = (f"{d.name}: index Size {d.size} bytes > "
                           f"max_html_bytes={config.max_html_bytes}")
                if not _left_out_on_failure(position, d, rec, config, "too_large"):
                    raise _Refused("too_large", message + _refusal_note(d, position, rec))
                too_large[d] = message
        docs = [_fetched(d, fetcher.get(d.url)) for d in chosen if d not in too_large]
        data = {doc.source: doc.data for doc in docs}
        sources = [_source_row(r, kept=r in data, data=data.get(r), size=r.size) for r in rows]
        for entry in sources:
            for d, message in too_large.items():
                if (d.sequence, d.name) == (entry["seq"], entry["name"]):
                    entry["reason"] = "too_large"
                    if notes is not None:
                        notes[(d.sequence, d.name)] = message
        return docs, sources

    complete = next((r for r in rows if r.name.lower().endswith(".txt") and not r.type), None)
    if complete is None:
        complete = SourceDoc(name=f"{rec.accession}.txt", type="",
                             description="Complete submission text file",
                             url=f"{base}/{rec.accession}.txt", sequence=0)
    resp = fetcher.get(complete.url)
    submission, encoding = decode_response(resp)
    try:
        parts = sgml_texts(submission, accession=rec.accession)
    except FilingIndexError as exc:
        raise _Refused("no_primary", str(exc)) from None
    # A part's bytes are its original bytes (the text encoded back with the charset it was
    # decoded with): HTML conversion then reads them under the part's own <meta charset>, and
    # refetch (``sgml_documents``) re-splits to the same hashes.
    texts = dict(parts)
    bodies = {d: part_bytes(text, encoding) for d, text in parts}
    chosen = _ordered([d for d, _ in parts], rec)
    sources = [_source_row(d, kept=d in chosen, data=bodies[d], size=None) for d, _ in parts]
    sources.append(_source_row(complete, kept=False, data=resp.content, size=complete.size))
    docs = []
    for d in chosen:
        body = bodies[d]
        # SGML names are often invented (doc<seq>.txt): the body decides, unless it is named .htm.
        kind = None if d.name.lower().endswith(_HTML_SUFFIXES) else (
            "html" if looks_like_html(body) else "text")
        # The decoded text goes along for HTML too: its U+FFFD are refused even where the
        # charset encoded them back as "?".
        docs.append(_Doc(d, body, kind, text=texts[d]))
    return docs, sources


def _fetched(doc: SourceDoc, resp) -> _Doc:
    """A document fetched by URL. Only its body is converted, past EDGAR's per-document
    ``<DOCUMENT><TYPE>…<TEXT>`` wrapper (as the SGML split strips it); ``data`` stays the bytes
    as fetched (inventory hash, ``refetch``). HTML by suffix: the body is a byte slice, so its
    own ``<meta charset>`` holds. A ``.txt`` is decoded with the fetcher's charset rule (as the
    SGML path is): converted as HTML from its body's original bytes when it opens an HTML
    document, else as text."""
    if doc.name.lower().endswith(_HTML_SUFFIXES):
        body = unwrap_edgar_html(resp.content)
        return _Doc(doc, resp.content, None, html=body if body is not resp.content else None)
    text, encoding = decode_response(resp)
    body = unwrap_edgar_document(text)
    html = part_bytes(body, encoding)  # the body's original bytes: its own <meta charset> holds
    if looks_like_html(html):
        return _Doc(doc, resp.content, "html", text=body, html=html)
    return _Doc(doc, resp.content, "text", text=body)


def _convert_and_assemble(rec: FilingRecord, docs: list[_Doc], sources: list[dict],
                          config: Config, notes: dict | None = None) -> tuple[str, dict]:
    by_key = {(s["seq"], s["name"]): s for s in sources}
    converted = []
    words: dict[tuple[int, str], int | None] = {}  # source words by document; None: not counted
    for position, doc in enumerate(docs):
        key = (doc.source.sequence, doc.source.name)
        try:
            # ``doc.html`` (a .txt's or a wrapped .htm's body) is converted when set, else
            # ``doc.data`` (a document as fetched, or an SGML part's own bytes); the inventory
            # always keeps the hash of ``doc.data``.
            conv = convert_document(
                doc.source.name, doc.html if doc.html is not None else doc.data,
                max_html_bytes=config.max_html_bytes,
                min_word_ratio=config.conversion_min_word_ratio,
                missing_words_tolerance=config.conversion_missing_words_tolerance,
                max_replacement_chars=config.conversion_max_replacement_chars,
                kind=doc.kind, text=doc.text)
        except ConversionRefused as exc:
            if _left_out_on_failure(position, doc.source, rec, config, exc.reason):
                words[key] = exc.source_words
                entry = by_key[key]
                entry["kept"], entry["reason"] = "skipped", exc.reason
                if exc.ratio is not None:
                    entry["ratio"] = exc.ratio
                if exc.replacement_chars is not None:
                    entry["replacement_chars"] = exc.replacement_chars
                if notes is not None:
                    notes[key] = str(exc)
                log.info("filings-markdown %s: exhibit left out: %s", rec.doc_id, exc)
                continue
            raise _Refused(exc.reason, str(exc) + _refusal_note(doc.source, position, rec)) \
                from None
        except Exception as exc:  # noqa: BLE001 - re-raised with the document's name
            raise _DocumentFailed(doc.source, exc) from exc
        words[key] = conv.source_words
        converted.append((doc.source, conv, doc.data))
    share, shares = _exhibit_loss_share(docs, sources, words, config)
    title = filing_title(rec.company, rec.sec_form, rec.period_of_report, rec.filing_date or "")
    markdown, sidecar = assemble_filing(converted, form=rec.sec_form, title=title,
                                        min_word_ratio=config.conversion_min_word_ratio)
    sidecar["conversion"]["missing_words_tolerance"] = config.conversion_missing_words_tolerance
    sidecar["conversion"]["max_replacement_chars"] = config.conversion_max_replacement_chars
    sidecar["conversion"]["exhibit_loss_share"] = share
    sidecar["conversion"]["max_exhibit_loss_share"] = config.max_exhibit_loss_share
    sidecar["conversion"]["exhibit_refuse_types"] = list(config.exhibit_refuse_types)
    sidecar["conversion"]["exhibit_loss_exempt_types"] = list(config.exhibit_loss_exempt_types)
    sidecar["conversion"]["skipped"] = [
        {"name": s["name"], "type": s["type"], "reason": s["reason"],
         **{k: s[k] for k in ("ratio", "replacement_chars") if k in s},
         **shares[(s["seq"], s["name"])]}
        for s in _skipped_exhibits(sources)]
    return markdown, sidecar


def _exhibit_loss_share(docs: list[_Doc], sources: list[dict],
                        words: dict[tuple[int, str], int | None],
                        config: Config) -> tuple[float, dict[tuple[int, str], dict]]:
    """The counted share of the filing its left-out exhibits hold
    (``Config.max_exhibit_loss_share``), and each left-out exhibit's own share by
    ``(seq, name)`` (``{share, share_unit, counted}``): by its source words over all text
    documents' source words, or, when its words were never counted (``too_large``: never
    parsed, maybe never downloaded), by its bytes over all text documents' bytes (as fetched;
    the index Size for one not downloaded). An exhibit of ``Config.exhibit_loss_exempt_types``
    has its share recorded but not counted (``counted: false``; still left out, visible and
    retried). Raises :class:`_Refused` ``exhibit_loss`` above the maximum, naming the counted
    documents."""
    fetched = {(d.source.sequence, d.source.name): len(d.data) for d in docs}
    left_out = _skipped_exhibits(sources)
    unfetched = [s for s in left_out if (s["seq"], s["name"]) not in fetched]
    total_words = sum(w for w in words.values() if w is not None)
    total_bytes = sum(fetched.values()) + sum(s["bytes"] or 0 for s in unfetched)
    parts, shares = [], {}
    for s in left_out:
        key = (s["seq"], s["name"])
        n = words.get(key)
        if n is not None:
            part, unit = (n / total_words if total_words else 0.0), "words"
        else:
            size = fetched.get(key, s["bytes"] or 0)
            part, unit = (size / total_bytes if total_bytes else 0.0), "bytes"
        counted = not _type_matches(s["type"] or "", config.exhibit_loss_exempt_types)
        shares[key] = {"share": float(part), "share_unit": unit, "counted": counted}
        if counted:
            parts.append((s, part, unit))
    share = float(sum(p for _, p, _ in parts))
    if share > config.max_exhibit_loss_share:
        named = ", ".join(f"{s['name']} ({s['reason']}, {p:.3f} by {unit})"
                          for s, p, unit in parts)
        raise _Refused("exhibit_loss", f"exhibits left out hold {share:.3f} of the filing > "
                       f"max_exhibit_loss_share={config.max_exhibit_loss_share}: {named}")
    return share, shares


def _has_retried_skip(rec: FilingRecord) -> bool:
    return any(s.get("kept") == "skipped" and s.get("reason") in RETRIED_SKIP_REASONS
               for s in rec.sources or [])


def _skipped_exhibits(sources: list[dict]) -> list[dict]:
    """The ``sources`` entries of the documents left out for a refusal reason."""
    return [s for s in sources if s["kept"] == "skipped" and s["reason"] in EXHIBIT_SKIP_REASONS]


def markdown_universe(
    ciks: Iterable[str],
    *,
    scope: Sequence[FormType] = (FormType.A1,),
    year_min: int | None = None,
    year_max: int | None = None,
    dry_run: bool = True,
    limit: int | None = None,
    config: Config | None = None,
    fetcher=None,
    storage: Storage | None = None,
    run_id: str | None = None,
    progress_every: int | None = None,
    overwrite: bool = False,
    only_skipped_exhibits: bool = False,
    workers: int | None = None,
) -> MarkdownReport:
    """Build the Markdown and sections sidecar of every selected filing (see the module).

    ``scope`` selects the records by taxonomy family (A1 by default) and ``year_min`` /
    ``year_max`` by filing year. ``limit`` (>= 0) caps the filings this run fetches
    (converted, refused or failed; ``would_convert`` in a dry run); up-to-date filings are
    skipped whatever the limit, at no cost. Records are walked newest first, issuer by issuer.
    ``progress_every`` (>= 1) prints a progress line to stderr every that many filings walked.
    ``overwrite`` re-converts up-to-date filings too (same writes: durable, no original kept).
    ``only_skipped_exhibits`` selects only the filings whose ``sources`` inventory has an
    exhibit left out for one of :data:`RETRIED_SKIP_REASONS`, and re-converts them even when up
    to date (the retry after a converter fix; the other filings are not walked).
    Manifests are read strictly: an empty one skips its issuer (``empty_manifests``), one
    that does not parse is an error of its issuer; neither stops the run.

    ``workers`` (default ``Config.filings_md_workers``; an int within 1-16) filings are fetched
    and converted at once (:class:`_Workers`); ``1`` is the sequential run. A ``fetcher`` given
    with several workers must say ``thread_safe`` (a ``Fetcher(thread_safe=True)``; better,
    :func:`sec_run_fetcher`), else ``ValueError``. Skip, limit and dry
    run are decided in this thread before a filing is handed to a worker (a dry run starts
    none), and this thread alone writes, saves manifests, appends to the trail and counts.
    A write run needs MarkItDown (the ``[live]`` extra): without it, ``MarkItDownUnavailable``
    before any request.
    """
    if limit is not None and limit < 0:
        raise ValueError(f"limit must be >= 0, got {limit}")
    if progress_every is not None and progress_every < 1:
        raise ValueError(f"progress_every must be >= 1, got {progress_every}")
    config = config or Config()
    workers = config.filings_md_workers if workers is None else workers
    if isinstance(workers, bool) or not isinstance(workers, int) \
            or not 1 <= workers <= MAX_FILINGS_MD_WORKERS:
        raise ValueError(f"workers must be an int within 1-{MAX_FILINGS_MD_WORKERS}, "
                         f"got {workers!r}")
    if not dry_run:
        # MarkItDown (the [live] extra) converts the HTML: checked before the first request, so a
        # base install fails at once (MarkItDownUnavailable) instead of fetching every filing.
        _html_converter()
    started = time.monotonic()
    storage = storage or Storage(config)
    report = MarkdownReport(workers=workers)
    if fetcher is not None and workers > 1 and getattr(fetcher, "thread_safe", None) is not True:
        raise ValueError(
            f"workers={workers} needs a thread-safe fetcher (its request spacing must hold "
            "across threads: one SEC budget): build it with Fetcher(config, thread_safe=True) "
            "(sec_run_fetcher(config, workers=N) also buckets every *.sec.gov host together), "
            "or pass workers=1")
    http = _CountingFetcher(fetcher or sec_run_fetcher(config, workers=workers), report)
    scope_set = set(scope)
    accepted = _acceptance_cache(http, config)

    def selected(cik: str, *, record: bool) -> list[FilingRecord]:
        """The issuer's selected records, newest first. An empty manifest file is skipped
        (counted, warned); one that does not parse is an error of this issuer only, which never
        counts toward the abort (``record`` False: the progress pre-count, nothing counted)."""
        try:
            manifest = storage.load_manifest(cik, strict=True)
        except ManifestUnreadable as exc:
            if not record:
                return []
            if exc.empty:
                report.empty_manifests += 1
                report.empty_manifest_ciks.append(cik)
                print(f"filings-markdown: warning: empty manifest for CIK {cik}, issuer skipped "
                      f"({exc})", file=sys.stderr, flush=True)
            else:
                report.errors += 1
                report.manifest_errors += 1
                item = {"source": TRAIL_SOURCE, "context": cik,
                        "url": str(config.manifest_file(cik)),
                        "error": f"unreadable manifest: {exc}"}
                report.error_items.append(item)
                if not dry_run:
                    _trail(storage, item, run_id=run_id, report=report)
            return []
        records = [r for r in manifest.values()
                   if r.form_type in scope_set and _in_years(r, year_min, year_max)
                   and (not only_skipped_exhibits or _has_retried_skip(r))]
        records.sort(key=lambda r: (r.filing_date or date.min, r.accession), reverse=True)
        return records

    ciks = list(ciks)
    # Only the count is kept: one issuer's records are held at a time (each carries its
    # ``sources`` inventory; ~17,000 of them would not be small).
    total = sum(len(selected(cik, record=False)) for cik in ciks) if progress_every else 0

    def attempted() -> int:  # filings fetched (an issuer's unreadable manifest is not one)
        return (report.converted + report.would_convert + report.refused_total
                + report.errors - report.manifest_errors)

    consecutive = 0

    def commit(result: _Result) -> None:
        nonlocal consecutive
        outcome = _commit(result, config=config, storage=storage, report=report, run_id=run_id)
        if outcome == "error":
            consecutive += 1
        elif outcome != "error_not_counted":
            consecutive = 0
        if consecutive >= config.filings_md_max_consecutive_errors and report.aborted is None:
            report.aborted = (
                f"aborted after {consecutive} consecutive errors "
                f"(Config.filings_md_max_consecutive_errors); last: "
                f"{report.error_items[-1]['error']}")
            log.error("filings-markdown %s", report.aborted)

    def work(rec: FilingRecord) -> _Result:
        return _guarded_work(rec, http=http, config=config, accepted=accepted)

    pool = (_Workers(workers, work, commit, aborted=lambda: report.aborted is not None,
                     abandon=http.stop_requests)
            if workers > 1 and not dry_run else None)

    def in_flight() -> int:  # submitted to a worker, not yet committed
        return len(pool) if pool is not None else 0

    walked = 0
    walked_ciks: set[str] = set()
    try:
        for cik in ciks:
            if report.aborted:
                break
            key = normalize_cik(cik)  # one issuer, however its CIK is spelled
            if pool is not None and key in walked_ciks:
                # An issuer listed twice: its first pass is written before its manifest is read
                # again, so the second pass skips (or redoes) exactly what a sequential run would.
                pool.drain()
                if report.aborted:
                    break
            walked_ciks.add(key)
            for rec in selected(cik, record=True):
                if pool is not None:
                    pool.poll()  # results done are written now, even in a stretch of skips
                    if report.aborted:
                        break
                walked += 1
                if not (overwrite or only_skipped_exhibits) and _up_to_date(config, rec):
                    report.skipped += 1
                elif limit is not None and attempted() + in_flight() >= limit:
                    report.left_by_limit += 1
                elif dry_run:
                    report.would_convert += 1
                else:
                    if pool is None:
                        commit(work(rec))
                    else:
                        pool.submit(rec)
                    if report.aborted:
                        break
                if progress_every and walked % progress_every == 0:
                    print(f"filings-markdown progress {walked}/{total} — "
                          f"converted={report.converted} skipped={report.skipped} "
                          f"would-convert={report.would_convert} "
                          f"refused={report.refused_total} "
                          f"errors={report.errors} requests={report.requests}",
                          file=sys.stderr, flush=True)
        if pool is not None:
            pool.drain()
    except BaseException:
        if pool is not None:
            pool.stop()
        raise
    finally:
        if pool is not None:
            pool.shutdown()
        report.wall_seconds = time.monotonic() - started
    return report


class _Workers:
    """``n`` threads fetching and converting filings (:func:`_guarded_work`); the caller's
    thread commits each result as it completes (``commit``: the only writer).

    At most ``2 * n`` filings are submitted and not yet committed (``n`` in flight, the others
    queued or done and waiting for the writer): :meth:`submit` blocks, committing, until the
    window has room. A filing in flight holds its documents (up to ``Config.max_html_bytes``
    each), so the memory bound is ``n`` filings' documents plus ``2 * n`` results (Markdown,
    sidecar). Results are committed in completion order (submission order among those done at
    once). Once ``aborted()`` holds, the queued filings are cancelled (never fetched) and only
    those in flight are waited for and committed."""

    def __init__(self, n: int, work: Callable[[FilingRecord], _Result],
                 commit: Callable[[_Result], None], *, aborted: Callable[[], bool],
                 abandon: Callable[[], None]):
        self._executor = ThreadPoolExecutor(max_workers=n, thread_name_prefix="filings-md")
        self._window = 2 * n
        self._work = work
        self._commit = commit
        self._aborted = aborted
        self._abandon = abandon
        self._pending: dict[Future, int] = {}  # submitted, not yet committed -> submission rank
        self._submitted = 0

    def __len__(self) -> int:
        return len(self._pending)

    def poll(self) -> None:
        """Commit the results already done, without waiting."""
        self._collect(block=False)

    def submit(self, rec: FilingRecord) -> None:
        self._pending[self._executor.submit(self._work, rec)] = self._submitted
        self._submitted += 1
        self._collect(block=False)
        while len(self._pending) >= self._window:
            self._collect(block=True)

    def _collect(self, *, block: bool) -> None:
        """Commit the results done (waiting for one at least when ``block``)."""
        if block:
            done, _ = wait(self._pending, return_when=FIRST_COMPLETED)
        else:
            done = [f for f in self._pending if f.done()]
        for future in sorted(done, key=self._pending.__getitem__):
            result = future.result()  # _guarded_work returns every Exception as a result
            del self._pending[future]
            self._commit(result)

    def _cancel_queued(self) -> None:
        for future in list(self._pending):
            if future.cancel():  # never started: nothing fetched, nothing to write
                del self._pending[future]

    def drain(self) -> None:
        """Commit every result still pending; once the run is aborted, cancel the queued."""
        while self._pending:
            if self._aborted():
                self._cancel_queued()
                if not self._pending:
                    break
            self._collect(block=True)

    def stop(self) -> None:
        """The run is stopping on an exception (a failed write, Ctrl-C): cancel the queued
        filings, wait for those in flight and commit them. A commit failing now is logged
        and the next one tried: the exception that stopped the run is the one raised. A second
        Ctrl-C meanwhile (``KeyboardInterrupt`` here) gives up the in-flight results: ``abandon``
        makes the workers' next request raise (:class:`RunInterrupted`), so each stops at it
        (a request already sent ends with its timeout and retries)."""
        try:
            self._cancel_queued()
            while self._pending:
                done, _ = wait(self._pending, return_when=FIRST_COMPLETED)
                for future in sorted(done, key=self._pending.__getitem__):
                    del self._pending[future]
                    try:
                        self._commit(future.result())
                    except Exception as exc:  # noqa: BLE001 - the first failure is re-raised
                        log.error("filings-markdown: could not write an in-flight filing "
                                  "while stopping: %s: %s", type(exc).__name__, exc)
        except KeyboardInterrupt:
            self._abandon()
            raise

    def shutdown(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)


def _guarded_work(rec: FilingRecord, **kw) -> _Result:
    """:func:`_work`, any exception escaping it an error of this filing (counted toward the
    abort): a worker's bug never stops the run nor loses the other filings."""
    try:
        return _work(rec, **kw)
    except Exception as exc:  # noqa: BLE001 - one bad filing must not stop the run
        url = index_url(rec.cik, rec.accession) or rec.accession
        return _Result(rec, "error", url, item={"source": TRAIL_SOURCE, "context": rec.doc_id,
                                                "url": url,
                                                "error": f"{type(exc).__name__}: {exc}"})


def _trail(storage: Storage, item: dict, *, run_id: str | None, report: MarkdownReport) -> None:
    """Append one row to the error trail now. A failed append is counted and logged, never
    raised: it must not hide the error it was recording, nor stop the run."""
    try:
        storage.record_errors([item], run_id=run_id)
    except Exception as exc:  # noqa: BLE001 - the trail is best effort; the report keeps it
        report.trail_write_failures += 1
        log.warning("filings-markdown: could not append to the error trail: %s", exc)


@dataclass
class _Result:
    """What :func:`_work` made of one filing, for :func:`_commit` to write and record.

    ``outcome`` is ``"converted"`` (``markdown``, ``sidecar``, ``sources``, ``notes`` and
    ``accepted_at`` set), ``"refused"`` (``reason``; ``item`` the trail row), ``"error"``
    (counts toward the abort) or ``"error_not_counted"`` (``item`` the trail row)."""

    rec: FilingRecord
    outcome: str
    url: str
    item: dict | None = None
    reason: str | None = None
    markdown: str = ""
    sidecar: dict = field(default_factory=dict)
    sources: list[dict] = field(default_factory=list)
    notes: dict = field(default_factory=dict)
    accepted_at: str | None = None


class _AcceptanceCache:
    """Each issuer's acceptance times (or the exception its submissions JSON raised), fetched
    once per run and shared by the workers: the first filing of an issuer fetches them, any
    other filing of that issuer waits for that one fetch (never a second request)."""

    def __init__(self, fetch: Callable[[str], dict[str, str | None]]):
        self._fetch = fetch
        self._lock = threading.Lock()
        self._issuers: dict[str, Future] = {}

    def get(self, cik: str) -> tuple[dict[str, str | None] | Exception, bool]:
        """The issuer's acceptance times or its exception, and whether this call fetched them
        (the issuer's first filing of the run)."""
        with self._lock:
            future = self._issuers.get(cik)
            first = future is None
            if first:
                future = self._issuers[cik] = Future()
        if first:
            try:
                value = self._fetch(cik)
            except Exception as exc:  # noqa: BLE001 - cached: one attempt per issuer per run
                value = exc
            except BaseException as exc:  # never leave the issuer's other filings waiting
                future.set_exception(exc)
                raise
            future.set_result(value)
        return future.result(), first


def _acceptance_cache(http: _CountingFetcher, config: Config) -> _AcceptanceCache:
    return _AcceptanceCache(lambda cik: acceptance_datetimes(
        cik, http, clock_zone=config.accepted_at_zone,
        midnight_is_placeholder=config.accepted_at_midnight_is_placeholder))


def _work(rec: FilingRecord, *, http: _CountingFetcher, config: Config,
          accepted: _AcceptanceCache) -> _Result:
    """Fetch and convert one filing; writes nothing and records nothing (a worker's part: safe
    off the main thread, the requests counted by ``http``). Fetch and conversion failures come
    back as an ``error`` result: ``"error_not_counted"`` for a 404, a named per-filing
    condition, or a filing of an issuer whose submissions JSON already failed (that failure
    counts once, for its first filing)."""
    url = index_url(rec.cik, rec.accession) or rec.accession
    submissions = _SUBMISSIONS.format(cik=rec.cik)
    stamps, first_of_issuer = accepted.get(rec.cik)
    try:
        # Fail closed: a filing written without its acceptance time would be skipped by every
        # later run and never get one. None is written only for an accession EDGAR lists.
        if isinstance(stamps, Exception):
            url = submissions
            raise stamps
        if rec.accession not in stamps:
            url = submissions
            raise _NamedError(f"accession {rec.accession} is absent from the submissions JSON "
                              f"of CIK {rec.cik}")
        notes: dict = {}
        docs, sources = _fetch(rec, http, config, notes)
        markdown, sidecar = _convert_and_assemble(rec, docs, sources, config, notes)
    except _Refused as exc:
        return _Result(rec, "refused", url, reason=exc.reason, item={
            "source": REFUSAL_SOURCE, "context": rec.doc_id, "url": url,
            "status": "refused", "reason": exc.reason, "error": str(exc)})
    except _DocumentFailed as failed:
        item = {"source": TRAIL_SOURCE, "context": rec.doc_id, "url": failed.doc.url or url,
                "error": str(failed)}
        counted = _counts_toward_abort(failed.cause)
        return _Result(rec, "error" if counted else "error_not_counted", url, item=item)
    except Exception as exc:  # noqa: BLE001 - one bad filing must not stop a 17,000-filing run
        item = {"source": TRAIL_SOURCE, "context": rec.doc_id,
                "url": getattr(getattr(exc, "response", None), "url", None) or url,
                "error": f"{type(exc).__name__}: {exc}"}
        counted = (first_of_issuer if isinstance(stamps, Exception)
                   else _counts_toward_abort(exc))
        return _Result(rec, "error" if counted else "error_not_counted", url, item=item)
    return _Result(rec, "converted", url, markdown=markdown, sidecar=sidecar, sources=sources,
                   notes=notes, accepted_at=stamps[rec.accession])


def _commit(result: _Result, *, config: Config, storage: Storage, report: MarkdownReport,
            run_id: str | None) -> str:
    """Write and record one filing's result (the main thread's part: the only writer); returns
    its ``outcome``. Refusals and errors are counted and trailed and the run goes on; a failed
    write or manifest save propagates (the run stops, and the next run redoes this filing: it
    is not up to date until its row is saved)."""
    rec = result.rec
    if result.outcome == "refused":
        report.refused[result.reason] = report.refused.get(result.reason, 0) + 1
        report.refused_items.append(result.item)
        _trail(storage, result.item, run_id=run_id, report=report)
        return "refused"
    if result.outcome != "converted":
        report.errors += 1
        report.error_items.append(result.item)
        _trail(storage, result.item, run_id=run_id, report=report)
        return result.outcome

    markdown, sidecar, sources, url = result.markdown, result.sidecar, result.sources, result.url
    accepted_at = result.accepted_at
    sidecar["accepted_at"] = accepted_at
    sidecar_text = json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n"
    md_path, sidecar_path = _paths(storage, rec)
    _atomic_write_text(md_path, markdown, durable=True)
    _atomic_write_text(sidecar_path, sidecar_text, durable=True)
    # The four always together: the sticky merge carries each one on its own.
    rec.markdown_path = str(md_path.relative_to(config.data_dir))
    rec.markdown_sha256 = text_sha256(markdown)
    rec.sections_path = str(sidecar_path.relative_to(config.data_dir))
    rec.sections_sha256 = text_sha256(sidecar_text)
    rec.accepted_at = accepted_at
    rec.sources = sources
    storage.save_records([rec], dry_run=False, durable=True)
    if not any(s["kind"] == "item" for s in sidecar["sections"]):
        report.no_items += 1
        report.no_items_items.append(rec.doc_id)
    for entry in _skipped_exhibits(sources):
        reason = entry["reason"]
        report.exhibits_skipped[reason] = report.exhibits_skipped.get(reason, 0) + 1
        report.exhibits_skipped_items.append(
            {"doc_id": rec.doc_id, "name": entry["name"], "reason": reason})
        _trail(storage, {"source": REFUSAL_SOURCE, "status": "exhibit_skipped",
                         "level": "warning", "reason": reason, "cik": rec.cik,
                         "accession": rec.accession, "context": rec.doc_id,
                         "document": entry["name"], "url": entry["url"] or url,
                         "error": result.notes.get((entry["seq"], entry["name"]))
                         or f"{entry['name']}: {reason}"}, run_id=run_id, report=report)
    report.converted += 1
    report.markdown_bytes += len(markdown.encode("utf-8"))
    return "converted"
