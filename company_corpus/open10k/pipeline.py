"""``open-10k import``: one data file at a time, downloaded, checked, read, written, deleted.

An interruption loses at most the current file: a filing counts as done only once its row is
saved, after its Markdown and its sidecar. The next run plans again from what is on disk, and does
not download a file it no longer needs.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sys
import time
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

import pyarrow.parquet as pq

from ..config import Config
from ..filings_md.pipeline import _paths
from ..models import FilingRecord
from ..storage import Storage, _atomic_write_text, text_sha256
from .build import build_filing
from .hub import DataFile, DataFileError, Hub
from .index import IndexMismatch
from .plan import Document, Members, Plan, PlannedFiling
from .restore import Text, restore_text
from .sec_archive import SecArchive
from .tokens import DecodeError, TokenTable, check_text

log = logging.getLogger(__name__)
SOURCE = "open_10k"


@dataclass
class ImportReport:
    planned: int = 0
    written: int = 0
    refused: Counter = field(default_factory=Counter)
    refused_items: list[dict] = field(default_factory=list)  # those of this run
    refused_before: int = 0  # by the plan, already in the trail: counted in ``refused`` only
    file_errors: list[dict] = field(default_factory=list)
    lost_with_file: int = 0  # filings of a data file that could not be read
    left: int = 0  # by --limit, or after the run stopped
    aborted: str | None = None
    files_read: int = 0
    bytes_downloaded: int = 0
    markdown_bytes: int = 0
    normalised: int = 0  # filings with a text left in its normalised form, not proven exact
    restored: int = 0  # filings with a text put back to the original, proven by its hash
    no_items: int = 0
    hours_known: int = 0
    without_name: int = 0  # rows whose ``company`` is empty
    wall_seconds: float = 0.0

    @property
    def refused_total(self) -> int:
        return sum(self.refused.values())


def _digest(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


#: What the plan was made from, read again in the data file, whose hash is checked.
_CHECKED = ("accession", "form", "filing_date", "ciks", "sequence", "document_type", "filename",
            "n_tokens", "text_sha256")


def _expected(p: PlannedFiling, d: Document) -> dict:
    return {"accession": p.accession, "form": p.form, "filing_date": p.filing_date,
            "ciks": list(p.ciks), "sequence": d.sequence, "document_type": d.type,
            "filename": d.filename, "n_tokens": d.n_tokens, "text_sha256": d.text_sha256}


def _read_texts(path: Path, filings: list[PlannedFiling]) -> Iterator[tuple[Document, list[int]]]:
    """The token ids of the wanted documents, by row, one row group in memory at a time. The
    whole index row is first compared with the file's: a wrong index may give a filing another
    date or another company as well as another text."""
    wanted = {d.row: (p, d) for p in filings for d in p.wanted}
    with pq.ParquetFile(path) as f:
        starts = [0]
        for g in range(f.num_row_groups):
            starts.append(starts[-1] + f.metadata.row_group(g).num_rows)
        if max(wanted) >= starts[-1]:
            raise IndexMismatch(f"{path.name}: row {max(wanted)} is past its end")
        checked = f.read(columns=list(_CHECKED))
        for row, (p, d) in wanted.items():
            found, expected = checked.slice(row, 1).to_pylist()[0], _expected(p, d)
            if found != expected:
                keys = [k for k in _CHECKED if found[k] != expected[k]]
                raise IndexMismatch(f"{path.name}, row {row}: the index gives another "
                                    f"{', '.join(keys)} for {p.accession}")
        del checked
        for g, rows in groupby(sorted(wanted), key=lambda r: bisect_right(starts, r) - 1):
            tokens = f.read_row_group(g, columns=["tokens"])["tokens"]
            for row in rows:
                values = tokens[row - starts[g]].values
                yield wanted[row][1], [] if values is None else values.to_numpy(
                    zero_copy_only=False).tolist()


def import_filings(plan: Plan, *, config: Config, hub: Hub, storage: Storage, members: Members,
                   archive: SecArchive, limit: int | None = None, keep_files: bool = False,
                   run_id: str | None = None) -> ImportReport:
    """Write the filings of ``plan``. A filing that cannot be proven is refused alone and named in
    the error trail; a data file that cannot be read is an error, its filings left for the next
    run; ``Config.open_10k_max_consecutive_errors`` of them in a row stop the run. An index that
    does not match its file raises :class:`IndexMismatch`."""
    started = time.monotonic()
    report = ImportReport(planned=len(plan.filings) + len(plan.refused))
    told = {planned.doc_id for planned in refused_before(plan, config)}
    for planned, reason in plan.refused:
        if planned.doc_id in told:
            report.refused[reason] += 1
            report.refused_before += 1
        else:
            _refuse(report, storage, planned, reason, reason.replace("_", " "), run_id)
    todo = plan.filings if limit is None else plan.filings[:limit]
    report.left = len(plan.filings) - len(todo)
    if todo:
        table = TokenTable.from_file(hub.tokenizer(), sha256=config.open_10k_tokenizer_sha256)
        by_number = {f.number: f for f in hub.files()}
        batches = [(by_number[n], list(g)) for n, g in groupby(todo, key=lambda p: p.file)]
        consecutive = 0
        for n, (data_file, filings) in enumerate(batches, start=1):
            if report.aborted:
                report.left += len(filings)
                continue
            path = hub.local(data_file)
            ours = False
            try:
                ours = _obtain(hub, data_file, path, report)
                _import_file(path, filings, table, config=config, storage=storage,
                             members=members, archive=archive, report=report, run_id=run_id)
                report.files_read += 1
                consecutive = 0
            except DataFileError as exc:
                consecutive += 1
                report.lost_with_file += len(filings)
                item = {"source": SOURCE, "context": data_file.name, "url": hub.url(data_file.name),
                        "error": str(exc)}
                report.file_errors.append(item)
                storage.record_errors([item], run_id=run_id)
                if consecutive >= config.open_10k_max_consecutive_errors:
                    report.aborted = f"{consecutive} data files in a row could not be read: {exc}"
            finally:
                if ours and not keep_files:
                    path.unlink(missing_ok=True)
            print(f"open-10k import: file {n}/{len(batches)} ({data_file.name}) — "
                  f"written={report.written} refused={report.refused_total} "
                  f"file-errors={len(report.file_errors)}", file=sys.stderr, flush=True)
    report.wall_seconds = time.monotonic() - started
    return report


def _obtain(hub: Hub, f: DataFile, path: Path, report: ImportReport) -> bool:
    """The data file at ``path``: the copy already there when it is the published one, else
    downloaded. True when this run downloaded it (it then deletes it)."""
    if path.is_file():
        if path.stat().st_size == f.size and _digest(path) == f.sha256:
            return False
        log.warning("open-10k: %s is not the published file: downloaded again", path)
    hub.download(f, path)
    report.bytes_downloaded += f.size
    return True


def _import_file(path: Path, filings: list[PlannedFiling], table: TokenTable, *, config: Config,
                 storage: Storage, members: Members, archive: SecArchive, report: ImportReport,
                 run_id: str | None) -> None:
    waiting: dict[int, list[PlannedFiling]] = {}  # last wanted row -> filings complete there
    for p in filings:
        waiting.setdefault(max(d.row for d in p.wanted), []).append(p)
    texts: dict[int, Text | DecodeError] = {}
    records: list[FilingRecord] = []
    try:
        for d, ids in _read_texts(path, filings):
            texts[d.row] = _decode(table, d, ids, max_tries=config.open_10k_restore_max_tries)
            for p in waiting.pop(d.row, ()):
                failed = next(((x, texts[x.row]) for x in p.wanted
                               if isinstance(texts[x.row], DecodeError)), None)
                if failed:
                    bad, exc = failed
                    _refuse(report, storage, p, exc.reason, f"{bad.name}: {exc}", run_id)
                    continue
                records.append(_write(p, {x.sequence: texts[x.row] for x in p.wanted},
                                      config=config, storage=storage, members=members,
                                      archive=archive, report=report))
            # Only the texts a waiting filing still needs stay in memory.
            needed = {x.row for ps in waiting.values() for p in ps for x in p.wanted}
            texts = {row: t for row, t in texts.items() if row in needed}
    finally:
        # Rows after the files, one save per company, and also when the run is stopping: a text
        # already replaced must not leave its row with the hashes of the former one.
        if records:
            storage.save_records(records, dry_run=False, durable=True)
            report.written += len(records)


def _decode(table: TokenTable, d: Document, ids: list[int], *, max_tries: int) -> Text | DecodeError:
    try:
        text = table.decode(ids, n_tokens=d.n_tokens)
        exact = check_text(text, text_sha256=d.text_sha256)
        if not text.strip():
            raise DecodeError("empty", "no text")
        original = None if exact else restore_text(text, text_sha256=d.text_sha256,
                                                   max_tries=max_tries)
        return Text(text if original is None else original, exact or original is not None,
                    None if not exact and max_tries < 1 else original is not None)
    except DecodeError as exc:
        return exc


def _write(planned: PlannedFiling, texts: dict[int, Text], *, config: Config,
           storage: Storage, members: Members, archive: SecArchive,
           report: ImportReport) -> FilingRecord:
    rec, markdown, sidecar = build_filing(planned, texts, config=config, members=members,
                                          archive=archive)
    sidecar_text = json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n"
    md_path, sidecar_path = _paths(storage, rec)
    _atomic_write_text(md_path, markdown, durable=True)
    _atomic_write_text(sidecar_path, sidecar_text, durable=True)
    rec.markdown_path = str(md_path.relative_to(config.data_dir))
    rec.markdown_sha256 = text_sha256(markdown)
    rec.sections_path = str(sidecar_path.relative_to(config.data_dir))
    rec.sections_sha256 = text_sha256(sidecar_text)
    report.markdown_bytes += len(markdown.encode("utf-8"))
    report.normalised += not sidecar["conversion"]["text_exact"]
    report.restored += sidecar["conversion"]["text_restored"]
    report.no_items += not any(s["kind"] == "item" for s in sidecar["sections"])
    report.hours_known += rec.accepted_at is not None
    report.without_name += not rec.company
    return rec


def refused_before(plan: Plan, config: Config) -> list[PlannedFiling]:
    """The filings ``plan`` refuses that an earlier run already refused for the same reason: every
    run leaves them out."""
    told = _refusals_told(config) if plan.refused else set()
    return [planned for planned, reason in plan.refused if (planned.doc_id, reason) in told]


def _refusals_told(config: Config) -> set[tuple[str, str]]:
    """``(doc_id, reason)`` of the refusals already in the error trail. The index refuses the same
    filings on every run: each is recorded, and counted as a failure of the run, once."""
    told = set()
    if config.discovery_errors_path.is_file():
        with config.discovery_errors_path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if SOURCE not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("source") == SOURCE \
                        and row.get("status") == "refused":
                    told.add((row.get("context"), row.get("reason")))
    return told


def _refuse(report: ImportReport, storage: Storage, planned: PlannedFiling, reason: str,
            message: str, run_id: str | None) -> None:
    item = {"source": SOURCE, "context": planned.doc_id, "status": "refused", "reason": reason,
            "cik": planned.cik, "accession": planned.accession, "error": message}
    report.refused[reason] += 1
    report.refused_items.append(item)
    storage.record_errors([item], run_id=run_id)
