"""``filings-markdown``: build each filing's Markdown and sections sidecar from EDGAR.

For every selected record of the issuers' manifests (A1 by default), in order:

1. skip it when ``markdown_path``, ``sections_path`` and ``markdown_sha256`` are set, both files
   exist and the Markdown on disk hashes to ``markdown_sha256`` (zero requests);
2. in a dry run, count it ``would_convert`` and fetch nothing (not even the submissions JSON);
3. fetch its ``<accession>-index.htm`` and its text documents (pre-2001 filings: the complete
   submission ``.txt``, split into its documents);
4. convert each document; one refusal refuses the filing (``refused[reason]``), nothing is
   written and the run goes on;
5. assemble the Markdown and the sidecar, and add ``accepted_at`` (one submissions-JSON call
   per issuer, cached for the run);
6. write ``<doc_id>.md`` and ``<doc_id>.sections.json`` atomically under the record's raw dir;
7. set the record's pointers, hash, ``accepted_at`` and ``sources`` inventory, and save the
   manifest (once per filing, so an interrupted run keeps every filing saved before it).

The original document bytes are never written to disk; their sha256 and size are kept in the
sidecar and in the manifest's ``sources`` inventory.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from ..config import Config
from ..http import Fetcher
from ..models import FilingRecord, index_url
from ..storage import Storage, _atomic_write_text, text_sha256
from ..taxonomy import FormType
from .accepted import acceptance_datetimes
from .assemble import assemble_filing, filing_title
from .convert import ConversionRefused, convert_document
from .index import (
    FilingIndexError,
    SourceDoc,
    needs_complete_submission,
    parse_index_page,
    sgml_documents,
    text_documents,
)

#: The error-trail ``source`` of this command's rows (``discovery_errors.jsonl``).
TRAIL_SOURCE = "filings-markdown"

#: The fetcher's own charset rule for text bodies (declared charset, else strict UTF-8, ...).
_decode_text = Fetcher._decode


@dataclass
class MarkdownReport:
    """Aggregate outcome of a ``filings-markdown`` run.

    ``refused`` maps a reason (``too_large``, ``low_word_ratio``, ``empty``, ``no_primary``) to
    the number of filings refused for it; ``refused_items`` names them. ``requests`` counts
    every HTTP request this run sent through its fetcher (index pages, documents, complete
    submissions, submissions JSON pages; a transient failure the fetcher retried counts once)
    and ``bytes_fetched`` the bytes of their bodies; ``markdown_bytes`` the Markdown written.
    """

    converted: int = 0
    skipped: int = 0
    would_convert: int = 0
    refused: dict[str, int] = field(default_factory=dict)
    errors: int = 0
    requests: int = 0
    bytes_fetched: int = 0
    markdown_bytes: int = 0
    error_items: list[dict] = field(default_factory=list)
    refused_items: list[dict] = field(default_factory=list)

    @property
    def refused_total(self) -> int:
        return sum(self.refused.values())


class _CountingFetcher:
    """Every request of the run goes through ``get``: counted, and its body size summed."""

    def __init__(self, inner, report: MarkdownReport):
        self._inner = inner
        self._report = report

    def get(self, url: str, **kw):
        self._report.requests += 1  # before the call: a failed request was still sent
        resp = self._inner.get(url, **kw)
        self._report.bytes_fetched += len(resp.content)
        return resp

    def get_text(self, url: str, **kw) -> str:
        return _decode_text(self.get(url, **kw))

    def get_json(self, url: str, **kw):
        return self.get(url, **kw).json()


class _Refused(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


def _in_years(rec: FilingRecord, year_min: int | None, year_max: int | None) -> bool:
    y = rec.year
    if year_min is not None and (y is None or y < year_min):
        return False
    return not (year_max is not None and (y is None or y > year_max))


def _paths(storage: Storage, rec: FilingRecord) -> tuple[Path, Path]:
    raw_dir = storage.raw_dir_for(rec)
    return raw_dir / f"{rec.doc_id}.md", raw_dir / f"{rec.doc_id}.sections.json"


def _up_to_date(config: Config, rec: FilingRecord) -> bool:
    """The record's Markdown, sidecar and hash agree with the disk."""
    if not (rec.markdown_path and rec.sections_path and rec.markdown_sha256):
        return False
    md, sidecar = config.data_dir / rec.markdown_path, config.data_dir / rec.sections_path
    if not (md.is_file() and sidecar.is_file()):
        return False
    digest = hashlib.sha256()
    with md.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest() == rec.markdown_sha256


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


def _source_row(doc: SourceDoc, *, kept: bool, data: bytes | None, size: int | None) -> dict:
    return {"seq": doc.sequence, "type": doc.type, "name": doc.name, "url": doc.url,
            "sha256": hashlib.sha256(data).hexdigest() if kept and data is not None else None,
            "bytes": len(data) if kept and data is not None else size,
            "kept": "markdown" if kept else "skipped"}


def _fetch(rec: FilingRecord, fetcher: _CountingFetcher
           ) -> tuple[list[tuple[SourceDoc, bytes]], list[dict]]:
    """The filing's text documents with their bytes (primary first), and the inventory."""
    url = index_url(rec.cik, rec.accession)
    if url is None:
        raise ValueError(f"not an EDGAR accession: {rec.accession!r}")
    base = url.rsplit("/", 1)[0]
    rows = parse_index_page(fetcher.get_text(url), base_url=base)
    if not rows:
        raise ValueError(f"the index page lists no document: {url}")
    if not needs_complete_submission(rows):
        chosen = _ordered(rows, rec)
        data = {d: fetcher.get(d.url).content for d in chosen}
        sources = [_source_row(r, kept=r in data, data=data.get(r), size=r.size) for r in rows]
        return [(d, data[d]) for d in chosen], sources

    complete = next((r for r in rows if r.name.lower().endswith(".txt") and not r.type), None)
    txt_url = complete.url if complete else f"{base}/{rec.accession}.txt"
    try:
        parts = sgml_documents(fetcher.get_text(txt_url), accession=rec.accession)
    except FilingIndexError as exc:
        raise _Refused("no_primary", str(exc)) from None
    bodies = dict(parts)
    chosen = _ordered([d for d, _ in parts], rec)
    sources = [_source_row(d, kept=d in chosen, data=body, size=len(body)) for d, body in parts]
    if complete is not None:
        sources.append(_source_row(complete, kept=False, data=None, size=complete.size))
    return [(d, bodies[d]) for d in chosen], sources


def _convert_and_assemble(rec: FilingRecord, docs: list[tuple[SourceDoc, bytes]],
                          config: Config) -> tuple[str, dict]:
    converted = []
    for doc, data in docs:
        try:
            conv = convert_document(doc.name, data, max_html_bytes=config.max_html_bytes,
                                    min_word_ratio=config.conversion_min_word_ratio)
        except ConversionRefused as exc:
            raise _Refused(exc.reason, str(exc)) from None
        converted.append((doc, conv, data))
    title = filing_title(rec.company, rec.sec_form, rec.period_of_report or "",
                         rec.filing_date or "")
    return assemble_filing(converted, form=rec.sec_form, title=title,
                           min_word_ratio=config.conversion_min_word_ratio)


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
) -> MarkdownReport:
    """Build the Markdown and sections sidecar of every selected filing (see the module).

    ``scope`` selects the records by taxonomy family (A1 by default) and ``year_min`` /
    ``year_max`` by filing year. ``limit`` caps the filings this run fetches (converted,
    refused or failed; ``would_convert`` in a dry run); up-to-date filings are skipped
    whatever the limit, at no cost. Records are walked newest first, issuer by issuer.
    """
    config = config or Config()
    storage = storage or Storage(config)
    report = MarkdownReport()
    http = _CountingFetcher(fetcher or Fetcher(config), report)
    scope_set = set(scope)
    accepted: dict[str, dict[str, str | None] | Exception] = {}

    def attempted() -> int:
        return report.converted + report.would_convert + report.refused_total + report.errors

    try:
        for cik in ciks:
            manifest = storage.load_manifest(cik)
            records = [r for r in manifest.values()
                       if r.form_type in scope_set and _in_years(r, year_min, year_max)]
            records.sort(key=lambda r: (r.filing_date or date.min, r.accession), reverse=True)
            for rec in records:
                if _up_to_date(config, rec):
                    report.skipped += 1
                    continue
                if limit is not None and attempted() >= limit:
                    continue
                if dry_run:
                    report.would_convert += 1
                    continue
                _one(rec, http=http, config=config, storage=storage, report=report,
                     accepted=accepted)
    finally:
        # Also on an interrupted run: the filings already refused or failed stay named.
        if not dry_run:
            storage.record_errors(report.error_items + report.refused_items, run_id=run_id)
    return report


def _one(rec: FilingRecord, *, http: _CountingFetcher, config: Config, storage: Storage,
         report: MarkdownReport, accepted: dict) -> None:
    """Fetch, convert, write and record one filing. Fetch and conversion failures are
    counted and the run goes on; a failed write or manifest save propagates (the run stops,
    and the next run redoes this filing: it is not up to date until its row is saved)."""
    url = index_url(rec.cik, rec.accession) or rec.accession
    try:
        if rec.cik not in accepted:
            try:
                accepted[rec.cik] = acceptance_datetimes(
                    rec.cik, http, clock_zone=config.accepted_at_zone,
                    midnight_is_placeholder=config.accepted_at_midnight_is_placeholder)
            except Exception as exc:  # noqa: BLE001 - cached: one attempt per issuer per run
                accepted[rec.cik] = exc
        stamps = accepted[rec.cik]
        if isinstance(stamps, Exception):
            # Fail closed: a filing written without its acceptance time would be skipped by
            # every later run and never get one.
            url = f"https://data.sec.gov/submissions/CIK{rec.cik}.json"
            raise stamps
        docs, sources = _fetch(rec, http)
        markdown, sidecar = _convert_and_assemble(rec, docs, config)
    except _Refused as exc:
        report.refused[exc.reason] = report.refused.get(exc.reason, 0) + 1
        report.refused_items.append({"source": TRAIL_SOURCE, "context": rec.doc_id,
                                     "url": url, "status": "refused", "reason": exc.reason,
                                     "error": str(exc)})
        return
    except Exception as exc:  # noqa: BLE001 - one bad filing must not stop a 17,000-filing run
        report.errors += 1
        report.error_items.append({"source": TRAIL_SOURCE, "context": rec.doc_id,
                                   "url": getattr(getattr(exc, "response", None), "url", None)
                                   or url, "error": f"{type(exc).__name__}: {exc}"})
        return

    accepted_at = stamps.get(rec.accession)
    sidecar["accepted_at"] = accepted_at
    md_path, sidecar_path = _paths(storage, rec)
    _atomic_write_text(md_path, markdown)
    _atomic_write_text(sidecar_path, json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n")
    # Pointer and hash always together: the sticky merge carries each one on its own.
    rec.markdown_path = str(md_path.relative_to(config.data_dir))
    rec.markdown_sha256 = text_sha256(markdown)
    rec.sections_path = str(sidecar_path.relative_to(config.data_dir))
    rec.accepted_at = accepted_at
    rec.sources = sources
    storage.save_records([rec], dry_run=False)
    report.converted += 1
    report.markdown_bytes += len(markdown.encode("utf-8"))
