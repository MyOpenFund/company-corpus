"""Manifest storage, deduplication, and the discovery-error audit trail.

Parallels ``cb_corpus.storage`` (manifest portion). Records are kept in
per-issuer JSONL at ``data/manifest/<cik>.jsonl``, keyed by the stable
``doc_id``. Saving is idempotent: an existing ``doc_id`` is updated in place
(metadata corrections) rather than duplicated. Raw-file download lands in
Phase 2; this module owns the metadata layer.
"""

from __future__ import annotations

import hashlib
import json
import os

try:  # POSIX only; fcntl.F_FULLFSYNC exists on macOS
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
import tempfile
import warnings
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from .config import Config, normalize_cik, normalize_lei
from .extract import clean_text
from .models import FilingRecord, ManifestNeedsMigration
from .paths import safe_component
from .submission import filename_from_url, parse_submission, select_primary
from .taxonomy import FormType, code_article
from .vocabulary import write_vocabulary


def _read_umask() -> int:
    """The process umask, read once at import.

    ``os.umask`` is a set-and-return call with no getter, so the only way to read
    the mask is to set it and put it back. That two-step is not atomic, so it is
    done here at import time -- before this process has spawned any thread that
    could create a file while the mask is momentarily 0o077.
    """
    value = os.umask(0o077)
    os.umask(value)
    return value


_UMASK = _read_umask()


def data_file_mode() -> int:
    """The permissions a corpus file must end up with.

    ``tempfile.mkstemp`` hardcodes 0o600 (it is built for secrets), so an atomic
    write through it produced manifests, tables, extracts and raw downloads that
    only the crawling account could read -- the RAG ingester and the NAS share
    consumers run as other accounts. Reapply what a plain ``open()`` would have
    given: 0o666 masked by the umask, i.e. the operator's own policy.

    The umask is the module-level ``_UMASK``, SNAPSHOT AT IMPORT and never read
    again -- ``os.umask`` has no getter, so reading it means setting it and
    putting it back, which is not atomic and must not happen once threads exist
    (see :func:`_read_umask`). The consequence to know: a process that changes
    its umask after importing this module keeps getting the modes the umask had
    at import. That is the right trade for a CLI (one process, one policy, set
    by the shell that launched it), and the wrong assumption for a long-lived
    server embedding this library and flipping umask per request -- such a
    caller should set its umask before the import, or set the modes itself.
    """
    return 0o666 & ~_UMASK


def _full_fsync(fd: int) -> None:
    """Flush ``fd`` to stable storage. On macOS ``os.fsync`` only reaches the drive's cache;
    ``fcntl(F_FULLFSYNC)`` asks the drive to flush it, so it is used when available (falling
    back to ``os.fsync`` when the filesystem refuses it)."""
    full = getattr(fcntl, "F_FULLFSYNC", None) if fcntl is not None else None
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
            return
        except OSError:
            pass
    os.fsync(fd)


def _atomic_write_text(path: Path, data: str, *, durable: bool = False) -> None:
    """Write ``data`` to ``path`` atomically: a UNIQUE tmp sibling + ``os.replace``.

    ``durable=True`` also flushes the file to stable storage before the rename and its
    directory after it (:func:`_full_fsync`: ``F_FULLFSYNC`` on macOS, else ``fsync``), so a
    power loss or a frozen host cannot leave an empty or truncated file under the final name (``filings-markdown`` writes its Markdown and sidecars this way). Off by default:
    the other writers keep their cost.

    An interrupt mid-write leaves a tmp file behind, never a truncated
    destination. The tmp name is unique per call: a fixed ``<name>.tmp`` sibling
    meant two writers of the same destination shared one temp path, so whichever
    called ``os.replace`` second died with FileNotFoundError and lost its whole
    write (DI-I1 / Rob-I9).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            # Undo mkstemp's 0o600 before the rename, so the destination is never
            # visible under its final name with owner-only permissions.
            os.fchmod(fd, data_file_mode())
            if durable:
                fh.flush()
                _full_fsync(fd)
        os.replace(tmp, path)  # atomic on the same filesystem (tmp is a sibling)
        if durable:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                _full_fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


#: Suffix of the sidecar that keeps the lines a rewrite would drop: ``<file>.corrupt``.
CORRUPT_SUFFIX = ".corrupt"


def corrupt_sidecar(path: Path) -> Path:
    """Where :func:`set_aside` keeps the unparseable lines of ``path``."""
    return path.with_name(path.name + CORRUPT_SUFFIX)


def set_aside(path: Path, bad: Sequence[tuple[int, str]], *, rel: str) -> int:
    """Append ``bad`` lines of ``path`` to its ``.corrupt`` sidecar, durably; return the count.

    Called just before ``path`` is rewritten without them (DI-M2): the readers skip an
    unparseable line so that one torn line cannot take down an issuer, and the rewrite
    used to erase it for good. One JSON object per line: ``at`` (UTC), ``file`` (``rel``),
    ``lineno``, ``line`` (as found, surrounding whitespace stripped). The sidecar is only appended to, and only ``verify``
    reads it (finding ``quarantined-lines``); what to do with a line is the operator's call.
    A crash between this and the rewrite leaves the line in both places: the next run sets
    it aside again, a duplicate entry rather than a loss.
    """
    if not bad:
        return 0
    sidecar = corrupt_sidecar(path)
    new = not sidecar.exists()
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    text = "".join(json.dumps({"at": at, "file": rel, "lineno": n, "line": line},
                              ensure_ascii=False) + "\n" for n, line in bad)
    with open(sidecar, "a", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        _full_fsync(fh.fileno())
    if new:
        dir_fd = os.open(sidecar.parent, os.O_RDONLY)
        try:
            _full_fsync(dir_fd)
        finally:
            os.close(dir_fd)
    return len(bad)


def text_sha256(text: str) -> str:
    """The sha256 of ``text`` as :func:`_atomic_write_text` stores it (UTF-8)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_submission(path: Path) -> str:
    """A stored submission's text exactly as written: no newline translation, so a primary
    re-derived from it hashes like the one the download decomposed from the fetched text."""
    with path.open(encoding="utf-8", newline="") as fh:
        return fh.read()


def primary_document(record: FilingRecord, raw: str):
    """The primary document of ``record`` within its complete submission ``raw`` (or None).

    One rule for the download (which writes it to ``primary_path`` and stamps its hash as
    ``primary_sha256``), ``verify --hash`` and ``migrate-contract`` (which re-derive that hash
    from the submission when the file at ``primary_path`` is no longer the decomposed one:
    an ownership summary supersedes it).
    """
    return select_primary(
        parse_submission(raw),
        primary_filename=filename_from_url(record.primary_doc_url),
        sec_form=record.sec_form,
    )


def _jsonl(rows: Iterable[dict]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


#: Natural key of a financials row *within* one entity's file: the period, its
#: frequency, the source that reported it, and the register's company /
#: consolidated basis. The entity is the file, so it is not part of the key.
#: This is the table's schema, not a tunable.
FINANCIALS_GROUP_KEY: tuple[str, ...] = ("source", "period_end", "frequency", "basis")

#: Natural key of an ownership row: the SEC accession. One filing is one
#: indivisible parse -- a Form 4 may legitimately carry two byte-identical
#: transaction lines, which a finer key would silently dedupe.
OWNERSHIP_GROUP_KEY: tuple[str, ...] = ("accession",)


#: Fields that identify a coverage row, most specific first. Each producer names
#: its subject differently (`orgnr`, `ch_number`, `ico`, `lei`, ...) and each
#: coverage file is per source, so one ordered list keys them all without a
#: per-producer literal. ``lei`` leads because it is the only identifier an
#: entity already has *before* the register resolves it: keying on the register
#: id first would file an entity's `unresolved` row and its later `ok` row as two
#: different entities. ``name`` is the last resort, for an unresolved spec that
#: never got an identifier. This is the coverage schema, not a tunable.
COVERAGE_KEY_FIELDS: tuple[str, ...] = (
    "lei", "orgnr", "ch_number", "be_number", "business_id", "rcs", "cvr",
    "registrikood", "ico", "entity_id", "name",
)


def coverage_key(row: dict) -> tuple:
    """Natural key of one coverage row: its first present identifier.

    A row carrying none of them (an unresolved spec with no name at all) keys on
    its own content, so identifier-less rows stay distinct instead of collapsing
    onto one another.
    """
    for field_name in COVERAGE_KEY_FIELDS:
        value = row.get(field_name)
        if value:
            return (field_name, value)
    return ("row", json.dumps(row, sort_keys=True, default=str))


#: The files a period summary may have, besides what its manifest row points at:
#: ``write_financial_summary`` writes the first two, ``render-pdf`` the third.
F1_ARTEFACT_SUFFIXES: tuple[str, ...] = (".primary.html", ".txt", ".pdf")


@dataclass
class F1PruneResult:
    """One issuer's prune: the records pruned (or to prune in a dry run), their files, the
    table groups dropped, the doc_ids of the records refused (a path or name check, another
    issuer's cik, a record also kept, a failed delete: each keeps its row) and the error items
    (one per refused record, plus one naming the tombstones a failed log append lost)."""

    records: list[FilingRecord] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    table_groups: int = 0
    refused: list[str] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _in_years(record: FilingRecord, since_year: int | None, until_year: int | None) -> bool:
    """The run's ``--years`` scope, on the period like ``build_summaries`` filters it.
    A record without a period is outside any year scope."""
    if since_year is None and until_year is None:
        return True
    end = record.period_of_report
    return end is not None and (since_year is None or end.year >= since_year) and (
        until_year is None or end.year <= until_year)


def _f1_group(record: FilingRecord) -> tuple:
    """The record's group in ``financials/<cik>.jsonl`` (source ``sec``, basis None). A missing
    frequency is None on both sides: ``FilingRecord`` reads it as ``""``, a legacy table row
    without the field as None, and the two must name the same group."""
    return _iso(record.period_of_report), record.frequency or None


def _row_f1_group(row: dict) -> tuple:
    """A table row's group, normalized like :func:`_f1_group`."""
    return row.get("period_end"), row.get("frequency") or None


class MisplacedRecord(RuntimeError):
    """An F1 row in ``manifest/`` or another family's row in the F1 index.

    Raised, never skipped: the next write of the file would drop a skipped row."""


class ManifestUnreadable(RuntimeError):
    """A manifest file that exists but holds no record, or a line that is not one, read
    strictly (``filings-markdown``): after a hard freeze a renamed-but-unflushed manifest can be
    empty or truncated, and reading it as "no record" would let the next save rewrite the
    issuer's manifest from almost nothing. Restore the file (backup, snapshot) and rerun.

    ``empty`` is True for a file of zero bytes or whitespace only (which may also be legitimate:
    an issuer whose rows all moved to the F1 index), False for a line that is not a record."""

    def __init__(self, message: str, *, empty: bool):
        super().__init__(message)
        self.empty = empty


class ShrinkGuardError(RuntimeError):
    """A write would drop more of a table than ``no_shrink_fraction`` allows."""


def group_key(fields: tuple[str, ...]):
    """Return a key function reading ``fields`` off a row, in order."""

    def _key(row: dict) -> tuple:
        return tuple(row.get(f) for f in fields)

    return _key


def merge_rows(existing: list[dict], incoming: list[dict], *, key) -> list[dict]:
    """Group-replace merge: the incoming batch replaces whole natural-key groups.

    A group the batch mentions is replaced by the batch's version of it, so a
    concept an issuer stopped reporting disappears with its period instead of
    surviving as a stale row from an older vintage. A group the batch does NOT
    mention is carried forward untouched, so a run narrowed by ``--years``,
    ``--ciks`` or ``--limit`` can no longer delete history: ``xbrl --years 2024``
    used to replace an issuer's whole table with 2024 (DI-C3), and a transient
    5xx on one register call used to erode a year per night (Rob-C8).

    Order is stable: stored groups keep their position, new groups are appended
    in the order the batch produced them.
    """
    order: list[tuple] = []
    groups: dict[tuple, list[dict]] = {}
    for row in existing:
        k = key(row)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(row)
    replacement: dict[tuple, list[dict]] = {}
    for row in incoming:
        k = key(row)
        if k not in replacement:
            replacement[k] = []
            if k not in groups:
                order.append(k)
        replacement[k].append(row)
    groups.update(replacement)
    return [row for k in order for row in groups[k]]


def _check_no_shrink(path: Path, before: set, after: set, *, fraction: float) -> None:
    """Refuse a write that loses more of a table than ``fraction`` allows.

    A merged write is monotone, so this can only fire under ``--replace`` --
    which is exactly the operation whose purpose is destruction and therefore
    the one that deserves a confirmation.

    The message names ``--replace --allow-shrink`` because every command that
    can reach this guard offers both flags: ``xbrl``, ``ownership``,
    ``eu-financials``, ``register-financials`` and (since this chantier)
    ``eu-acquire``, all through ``cli._add_table_write_flags``. A future writer
    reachable from a command WITHOUT them would make the remedy a lie, so wire
    the flags in with the command.
    """
    if len(after) >= len(before):
        return
    lost = len(before) - len(after)
    if lost > len(before) * fraction:
        raise ShrinkGuardError(
            f"{path}: refusing to drop {lost} of {len(before)} record group(s) "
            f"(no_shrink_fraction={fraction}). "
            "Re-run with --replace --allow-shrink to force.")


@dataclass
class SaveStats:
    """Outcome of merging a batch of records into a manifest."""

    seen: int = 0
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    #: Unparseable lines the write set aside in ``<file>.corrupt`` (or would, dry run).
    quarantined: int = 0

    def __iadd__(self, other: "SaveStats") -> "SaveStats":
        self.seen += other.seen
        self.added += other.added
        self.updated += other.updated
        self.unchanged += other.unchanged
        self.quarantined += other.quarantined
        return self


@dataclass
class DownloadResult:
    """Outcome of fetching + decomposing a single filing."""

    doc_id: str
    # downloaded | repaired | skipped | would-download | would-repair | empty | error
    status: str
    bytes: int = 0
    error: str | None = None


@dataclass
class RenderResult:
    """Outcome of rendering a single filing's primary document to PDF."""

    doc_id: str
    status: str  # rendered | skipped | would-render | no-primary | error
    error: str | None = None


class Storage:
    """Read/write per-issuer manifests and append discovery errors."""

    def __init__(self, config: Config | None = None):
        self.config = config or Config()
        #: Tables this Storage has already replaced, under ``replace_tables``.
        #: One Storage is one run, so replacement is spent once per table and
        #: every later write of that table merges (see ``_write_table``).
        self._replaced: set[Path] = set()

    # ---- manifests (vault documents, families Config.vault_families) and the F1 index ----
    def load_manifest(self, cik: str, *, strict: bool = False) -> dict[str, FilingRecord]:
        """Return ``{doc_id: FilingRecord}`` for an issuer's manifest (empty if none).

        ``strict=True`` raises :class:`ManifestUnreadable` for a file that exists but holds no
        record, for any line that is not a record (instead of the default skip-and-warn), or
        for a file that is not UTF-8 (``empty=False``; the default read raises
        ``UnicodeDecodeError`` as before).

        Never an F1 record: F1 lives in its own index (:meth:`load_f1`); an F1 row here raises
        :class:`MisplacedRecord`. A row in the pre-contract form raises
        :class:`ManifestNeedsMigration` (run ``migrate-contract --write``).
        """
        return self._read_records(self.config.manifest_file(cik), f1=False, strict=strict)

    def load_f1(self, cik: str) -> dict[str, FilingRecord]:
        """Return ``{doc_id: FilingRecord}`` of an issuer's F1 index (``derived/f1/<cik>.jsonl``)."""
        return self._read_records(self.config.f1_index_file(cik), f1=True)

    def _read_records(self, path: Path, *, f1: bool, strict: bool = False,
                      bad: list[tuple[int, str]] | None = None) -> dict[str, FilingRecord]:
        """``{doc_id: record}`` of one JSONL file: the F1 index (``f1``) or a manifest.

        A row of the other kind raises :class:`MisplacedRecord`, a pre-contract row (``form_type``,
        no ``doc_type``) :class:`ManifestNeedsMigration`: both name the line. Only a line that
        is not a record is skipped (with a warning): unparseable JSON, or a row missing a
        required field -- a row with neither ``doc_type`` nor ``form_type`` among them.
        ``bad`` collects each skipped line as ``(lineno, line)``, for :func:`set_aside`."""
        records: dict[str, FilingRecord] = {}
        if not path.exists():
            return records
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            if not strict:
                raise
            raise ManifestUnreadable(
                f"{path}: not UTF-8 ({exc}); the file may have been damaged by a crash: "
                "restore it before rerunning", empty=False) from None
        for lineno, line in enumerate(content.split("\n"), 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = FilingRecord.from_row(json.loads(line))
            except ManifestNeedsMigration as exc:
                raise ManifestNeedsMigration(f"{path}:{lineno}: {exc}") from None
            except (json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
                if strict:
                    raise ManifestUnreadable(
                        f"{path}:{lineno}: not a manifest record ({exc}); the file may have "
                        "been truncated by a crash: restore it before rerunning",
                        empty=False) from None
                # One corrupt line (e.g. from an interrupted legacy write) must not
                # take down the whole issuer's manifest -- skip it and warn.
                warnings.warn(f"{path}:{lineno}: skipping unparseable manifest row ({exc})",
                              stacklevel=3)
                if bad is not None:
                    bad.append((lineno, line))
                continue
            if (rec.form_type is FormType.F1) != f1:
                where = "the F1 index; its place is manifest/" if f1 else \
                    "manifest/; F1 lives in derived/f1/ (`verify` reports it)"
                code = rec.form_type.code
                raise MisplacedRecord(
                    f"{path}:{lineno}: {code_article(code)} {code} row ({rec.doc_id}) in {where}")
            records[rec.doc_id] = rec
        if strict and not records:
            raise ManifestUnreadable(
                f"{path}: the file exists but holds no record (empty or truncated by a crash?): "
                "restore it before rerunning", empty=True)
        return records

    def save_records(
        self, records: Iterable[FilingRecord], *, dry_run: bool = True, durable: bool = False
    ) -> SaveStats:
        """Merge ``records`` into their per-issuer manifests.

        With ``dry_run=True`` (default) nothing is written; the returned stats
        still reflect what *would* change. Records are grouped by CIK so a batch
        spanning issuers is handled in one call.

        Only vault documents: a record whose family is not in ``Config.vault_families``
        (F1 above all: :meth:`save_f1`) raises ``ValueError`` before anything is written.

        ``durable=True`` (``filings-markdown``, which saves once per filing over a long
        unattended run) reads the stored manifest strictly (:class:`ManifestUnreadable`) and
        writes it with fsync (``_atomic_write_text(durable=True)``). Other callers keep the
        default.
        """
        records = list(records)
        allowed = set(self.config.vault_families)
        refused = sorted({r.form_type.code for r in records if r.form_type.family not in allowed})
        if refused:
            raise ValueError(
                f"refusing to write {', '.join(refused)} record(s) to manifest/: only the "
                f"families {self.config.vault_families} (Config.vault_families) are vault "
                "documents (F1 goes to the F1 index: Storage.save_f1)")
        return self._save_grouped(records, f1=False, dry_run=dry_run, durable=durable)

    def save_f1(self, records: Iterable[FilingRecord], *, dry_run: bool = True) -> SaveStats:
        """Merge F1 records into their per-issuer F1 index, as :meth:`save_records` merges a
        manifest (same merge, same sticky pointers). Any other family raises ``ValueError``."""
        records = list(records)
        refused = sorted({r.form_type.code for r in records if r.form_type is not FormType.F1})
        if refused:
            raise ValueError(f"refusing to write {', '.join(refused)} record(s) to the F1 index")
        return self._save_grouped(records, f1=True, dry_run=dry_run)

    def _save_grouped(self, records: list[FilingRecord], *, f1: bool,
                      dry_run: bool, durable: bool = False) -> SaveStats:
        by_cik: dict[str, list[FilingRecord]] = {}
        for rec in records:
            by_cik.setdefault(normalize_cik(rec.cik), []).append(rec)

        total = SaveStats()
        for cik, recs in by_cik.items():
            total += self._save_cik(cik, recs, f1=f1, dry_run=dry_run, durable=durable)
        return total

    def _carry_sticky(self, prior: FilingRecord, rec: FilingRecord) -> None:
        """Fill the incoming record's empty artefact pointers from the stored one.

        ``EdgarSubmissions.discover`` builds a fresh record on every run with
        ``submission_path``/``submission_sha256``/``primary_sha256``/``primary_path``/
        ``text_path``/``pdf_path``/``markdown_path``/``markdown_sha256``/``sections_path``/
        ``sections_sha256``/``accepted_at``/``sources`` unset -- those are only ever written by
        ``fetch_and_store``, ``render_record`` and ``filings-markdown``. The merge used to REPLACE the stored record with that
        fresh one, so a second ``discover --write`` orphaned every downloaded
        byte and destroyed the corpus's hash chain (DI-C1). Only *empty*
        incoming fields are filled, so a run that genuinely re-derives an
        artefact still wins.
        """
        for name in self.config.sticky_manifest_fields:
            if not getattr(rec, name, None) and getattr(prior, name, None):
                setattr(rec, name, getattr(prior, name))

    def _save_cik(
        self, cik: str, records: list[FilingRecord], *, f1: bool = False, dry_run: bool,
        durable: bool = False,
    ) -> SaveStats:
        path = self.config.f1_index_file(cik) if f1 else self.config.manifest_file(cik)
        bad: list[tuple[int, str]] = []
        existing = self._read_records(path, f1=f1, strict=durable, bad=bad)
        stats = SaveStats(seen=len(records))
        changed = False
        for rec in records:
            prior = existing.get(rec.doc_id)
            if prior is None:
                existing[rec.doc_id] = rec
                stats.added += 1
                changed = True
            elif prior.to_row() != rec.to_row():
                self._carry_sticky(prior, rec)
                if prior.to_row() != rec.to_row():
                    existing[rec.doc_id] = rec
                    stats.updated += 1
                    changed = True
                else:
                    # Nothing but the pointers differed: not an update.
                    stats.unchanged += 1
            else:
                stats.unchanged += 1

        if changed:
            # The rewrite below drops every line the read skipped: keep them first.
            stats.quarantined = len(bad)
        if changed and not dry_run:
            self._set_aside(path, bad)
            if f1:
                self._write_f1(cik, existing.values())
            else:
                self._write_manifest(cik, existing.values(), durable=durable)
        return stats

    def _write_records(self, path: Path, records: Iterable[FilingRecord], *,
                       durable: bool = False) -> None:
        # Deterministic order: by filing date then accession, for stable diffs.
        ordered = sorted(
            records,
            key=lambda r: (r.filing_date or date.min, r.accession),
        )
        preference = self.config.vault_artifact_preference
        _atomic_write_text(path, _jsonl(rec.to_row(artifact_preference=preference)
                                        for rec in ordered),
                           durable=durable or self.config.durable_records)

    def _write_manifest(self, cik: str, records: Iterable[FilingRecord], *,
                        durable: bool = False) -> None:
        self._write_records(self.config.manifest_file(cik), records, durable=durable)
        # The vault checks these rows against the corpus vocabulary: it travels with them.
        write_vocabulary(self.config)

    def _write_f1(self, cik: str, records: Iterable[FilingRecord]) -> None:
        self._write_records(self.config.f1_index_file(cik), records)

    # ---- download + decomposition (Phase 2) ----
    def raw_dir_for(self, record: FilingRecord) -> Path:
        year = str(record.year) if record.year else "unknown"
        return self.config.raw_dir / record.cik / record.form_type.code / year

    def _rel(self, path: Path) -> str:
        return str(path.relative_to(self.config.data_dir))

    def _set_aside(self, path: Path, bad: Sequence[tuple[int, str]]) -> int:
        """:func:`set_aside` with ``file`` relative to the data dir (absolute outside it)."""
        if not bad:
            return 0
        try:
            rel = self._rel(path)
        except ValueError:
            rel = str(path)
        return set_aside(path, bad, rel=rel)

    def _needs_repair(self, record: FilingRecord) -> bool:
        """Is a stored submission only half-processed?

        The skip test used to be ``sub_path.exists()`` alone, so an interrupt
        (SIGTERM, OOM, disk-full) between writing the submission and saving the
        manifest left the document permanently stuck: no primary, no cleaned
        text, no hash, invisible to every reader of the manifest forever, recoverable only
        by re-downloading every byte with ``--overwrite`` (Rob-C4). A missing
        ``submission_sha256`` is the marker: it is set by every complete pass, and it is
        also what a wiped record (DI-C1) or a legacy row lacks (DI-M10). A
        pointer aimed at bytes that are no longer on disk counts too -- since
        DI-C1 made the pointers sticky, a dangling one can never clear itself.

        "Complete" therefore means: a hash is stamped and *every SET pointer
        exists*. An UNSET pointer is not incompleteness -- a legacy row whose
        ``text_path`` is None is complete and must not be re-worked every night.
        The hash is deliberately NOT recomputed from the bytes on disk: every
        write this tool makes is atomic (``_atomic_write_text``), so a truncated
        file cannot come from the tool, and re-hashing every stored submission
        would turn a metadata check into a full corpus re-read.

        ``record.submission_path`` is not checked: the only caller sets it from a
        ``sub_path`` it has just seen on disk, so that pointer is live by
        construction.
        """
        if not record.submission_sha256:
            return True
        for rel in (record.primary_path, record.text_path):
            if rel and not (self.config.data_dir / rel).exists():
                return True
        return False

    def _decompose(self, record: FilingRecord, raw: str, dest_dir: Path) -> None:
        """Hash the submission and write the primary + cleaned-text artefacts.

        Shared by the download and the repair paths, and -- unlike the inline
        version it replaces -- always called from INSIDE the caller's ``try``:
        one malformed submission used to abort the whole nightly download run
        mid-issuer, which is precisely how a half-processed document is created
        (Rob-C4).

        The record is mutated only once every byte is parsed and written. The
        old inline version stamped the hash before parsing, so a parse that
        blew up left a record that ``_needs_repair`` would call complete --
        stuck forever, because DI-C1 made the pointers sticky and a later save
        can no longer clear them.
        """
        if not raw.strip():
            # A truncated or interrupted transfer. Adopting it would stamp the
            # hash of nothing on the record and declare the document done.
            raise ValueError(
                "stored submission is empty (re-download with --overwrite)"
            )

        submission_sha256 = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()
        primary = primary_document(record, raw)
        primary_rel = text_rel = primary_sha256 = None
        if primary and primary.text:
            ext = Path(primary.filename).suffix or ".txt"
            primary_path = dest_dir / f"{record.doc_id}.primary{ext}"
            _atomic_write_text(primary_path, primary.text)
            primary_rel = self._rel(primary_path)
            primary_sha256 = text_sha256(primary.text)

            text_path = dest_dir / f"{record.doc_id}.txt"
            _atomic_write_text(text_path, clean_text(primary.text, primary.filename))
            text_rel = self._rel(text_path)

        if not primary_rel:
            # No primary came out of these bytes, and the record still points at
            # a derived file that is not on disk. Stamping the hash here would
            # call the document repaired while leaving the dangling pointer in
            # place (it is sticky since DI-C1, so clearing it would not help
            # either): `_needs_repair` fires again next run and the same
            # document is reported as `repaired` every night, inflating
            # `docs_new` forever. Only a re-fetch can settle it.
            for rel in (record.primary_path, record.text_path):
                if rel and not (self.config.data_dir / rel).exists():
                    raise ValueError(
                        "submission yields no primary document but the record "
                        f"points at missing {rel}; re-download with --overwrite"
                    )

        record.submission_sha256 = submission_sha256
        if primary_rel:
            record.primary_path = primary_rel
            record.text_path = text_rel
            record.primary_sha256 = primary_sha256

    def fetch_and_store(
        self,
        record: FilingRecord,
        fetcher,
        *,
        dry_run: bool = False,
        overwrite: bool = False,
    ) -> DownloadResult:
        """Download a filing's complete submission and decompose it.

        Writes three layered artifacts under ``data/raw/<cik>/<form>/<year>/``:
        the full submission (``.submission.txt``), the decomposed primary
        document (``.primary<ext>``), and cleaned text (``.txt``). Mutates
        ``record`` with the resulting paths and hashes.

        Idempotent *and* convergent: an existing submission is skipped only when
        the derived artefacts are actually there, otherwise it is repaired from
        the bytes already on disk -- no network, no ``--overwrite`` (Rob-C4).

        A stored submission that is empty, or that yields no primary while the
        record still points at a missing artefact, cannot be settled from disk:
        it is returned as an ``error`` (never a repeating ``repaired``) and its
        remedy is in the error text -- re-download it with ``--overwrite``.
        """
        dest_dir = self.raw_dir_for(record)
        sub_path = dest_dir / f"{record.doc_id}.submission.txt"

        if sub_path.exists() and not overwrite:
            record.submission_path = self._rel(sub_path)
            if not self._needs_repair(record):
                return DownloadResult(record.doc_id, "skipped")
            if dry_run:
                return DownloadResult(record.doc_id, "would-repair")
            try:
                raw = read_submission(sub_path)
                self._decompose(record, raw, dest_dir)
            except Exception as exc:  # noqa: BLE001
                return DownloadResult(record.doc_id, "error",
                                      error=f"repairing stored submission: {exc}")
            return DownloadResult(record.doc_id, "repaired")

        if dry_run:
            return DownloadResult(record.doc_id, "would-download")
        if not record.submission_url:
            return DownloadResult(record.doc_id, "error", error="no submission_url")

        try:
            raw = fetcher.get_text(record.submission_url)
            data = raw.encode("utf-8", "replace")
            _atomic_write_text(sub_path, raw)
            record.submission_path = self._rel(sub_path)
            self._decompose(record, raw, dest_dir)
        except Exception as exc:  # noqa: BLE001
            return DownloadResult(record.doc_id, "error", error=str(exc))

        return DownloadResult(record.doc_id, "downloaded", bytes=len(data))

    # ---- PDF rendering (Phase 3, separate batch) ----
    def render_record(
        self,
        record: FilingRecord,
        renderer,
        *,
        dry_run: bool = False,
        overwrite: bool = False,
    ) -> RenderResult:
        """Render a filing's primary document to PDF via ``renderer``.

        ``renderer`` is a ``Callable[[Path, Path], None]`` (see
        :func:`company_corpus.render.make_chrome_renderer`). Requires the
        primary document to have been downloaded (Phase 2). Mutates ``record``
        with ``pdf_path``. Idempotent: an existing PDF is skipped unless
        ``overwrite``.
        """
        if not record.primary_path:
            return RenderResult(record.doc_id, "no-primary")

        src = self.config.data_dir / record.primary_path
        if not src.exists():
            return RenderResult(record.doc_id, "no-primary",
                                error=f"primary not on disk: {record.primary_path}")

        pdf_path = self.raw_dir_for(record) / f"{record.doc_id}.pdf"
        if pdf_path.exists() and not overwrite:
            record.pdf_path = self._rel(pdf_path)
            return RenderResult(record.doc_id, "skipped")
        if dry_run:
            return RenderResult(record.doc_id, "would-render")

        try:
            renderer(src, pdf_path)
        except Exception as exc:  # noqa: BLE001
            return RenderResult(record.doc_id, "error", error=str(exc))

        record.pdf_path = self._rel(pdf_path)
        return RenderResult(record.doc_id, "rendered")

    # ---- XBRL financials (Phase 4) ----
    def store_companyfacts(self, cik: str, facts: dict) -> tuple[str, str]:
        """Write the raw company-facts JSON once per issuer. Returns (rel_path, sha256)."""
        cik = normalize_cik(cik)
        path = self.config.raw_dir / cik / "F1" / "companyfacts.json"
        blob = json.dumps(facts, ensure_ascii=False)
        _atomic_write_text(path, blob)
        return self._rel(path), hashlib.sha256(blob.encode("utf-8")).hexdigest()

    # ---- the read-merge-write table core ----
    def _read_table(self, path: Path,
                    bad: list[tuple[int, str]] | None = None) -> list[dict]:
        """Read a JSONL table. An unparseable line is skipped with a warning --
        the same tolerance ``load_manifest`` has -- rather than aborting a merge
        and thereby turning one bad line into a full-table replacement. ``bad``
        collects each skipped line as ``(lineno, line)``, for :func:`set_aside`."""
        if not path.exists():
            return []
        rows: list[dict] = []
        for lineno, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                warnings.warn(f"{path}:{lineno}: skipping unparseable table row ({exc})",
                              stacklevel=2)
                if bad is not None:
                    bad.append((lineno, line))
        return rows

    def _write_table(self, path: Path, rows: Iterable[dict], *, key) -> Path:
        """Read-merge-write one JSONL table, atomically, with the no-shrink guard.

        ``Config.replace_tables`` (the CLI's ``--replace``) restores the old
        wholesale-replacement behaviour; the guard then refuses a write that
        drops more than ``Config.no_shrink_fraction`` of the table's groups.

        Replacement is by the RUN, not by the write: the first write of a table
        in this run replaces what was stored, every later write of that same
        table merges into the run's own output. Several producers write one
        entity's table many times per run -- ``build_ch_financials`` once per zip
        member, ``build_lu_financials`` once per yearly file, BE/DK/FI likewise
        -- so a per-write replacement made ``--replace`` either a wall of shrink
        errors or (with ``--allow-shrink``) a silent "last member wins" that kept
        one year of the years the run had just produced.
        """
        rows = list(rows)
        bad: list[tuple[int, str]] = []
        existing = self._read_table(path, bad)
        replace = self.config.replace_tables and path not in self._replaced
        merged = rows if replace else merge_rows(existing, rows, key=key)
        _check_no_shrink(path, {key(r) for r in existing}, {key(r) for r in merged},
                         fraction=self.config.no_shrink_fraction)
        self._set_aside(path, bad)
        _atomic_write_text(path, _jsonl(merged), durable=self.config.durable_records)
        # Marked only once the bytes are down: a write the guard refused replaced
        # nothing, so it must not spend this table's one replacement.
        if self.config.replace_tables:
            self._replaced.add(path)
        return path

    def _write_financials_table(
        self, ident: str, rows: Iterable[dict], *, subdir: Path
    ) -> str:
        """Merge a per-entity financials JSONL table into ``<subdir>/<ident>.jsonl``.

        Shared core for the SEC/EU/register writers below: they differ only by the
        target subdirectory (and how ``ident`` is normalized by the caller). The
        write is a group-replace merge on :data:`FINANCIALS_GROUP_KEY`, so a run
        narrowed by ``--years`` / ``--ciks`` / ``--limit`` -- or one that lost a
        register call to a transient 5xx -- updates the periods it saw and leaves
        the rest of the issuer's history where it was (DI-C3, Rob-C8).

        ``ident`` reaches here from a spec file or a register payload, so it is
        checked here rather than trusted: ``write_register_financials_table(
        "../../x")`` used to create a table two levels above ``data/`` (Rob-C7 /
        DI-M4). One choke point, so no writer added later can skip it.
        """
        ident = safe_component(ident, max_length=self.config.max_path_component_length)
        path = self._write_table(subdir / f"{ident}.jsonl", rows,
                                 key=group_key(FINANCIALS_GROUP_KEY))
        return self._rel(path)

    def write_financials_table(self, cik: str, rows: Iterable[dict]) -> str:
        """Write the normalized, queryable facts table data/financials/<cik>.jsonl."""
        return self._write_financials_table(
            normalize_cik(cik), rows, subdir=self.config.financials_dir
        )

    def write_eu_financials_table(self, lei: str, rows: Iterable[dict]) -> str:
        """Write the normalized EU IFRS facts table data/financials_eu/<LEI>.jsonl.

        The LEI is normalised the way the SEC writer normalises its CIK: this
        writer used to pass the caller's raw LEI straight through, so a
        lower-case LEI in a spec file opened a second file for an issuer that
        already had one (DI-I7). :func:`~company_corpus.config.normalize_lei`
        raises ``ValueError`` on anything that is not a 20-character LEI.
        """
        return self._write_financials_table(
            normalize_lei(lei), rows, subdir=self.config.financials_eu_dir
        )

    def write_register_financials_table(self, entity_id: str, rows: Iterable[dict]) -> str:
        """Write the register financials table data/financials_register/<entity_id>.jsonl."""
        return self._write_financials_table(
            entity_id, rows, subdir=self.config.financials_register_dir
        )

    def write_financial_summary(self, record: FilingRecord, html: str, text: str) -> None:
        """Write a period summary's HTML (primary) + clean text; mutate record paths."""
        dest_dir = self.raw_dir_for(record)
        primary = dest_dir / f"{record.doc_id}.primary.html"
        _atomic_write_text(primary, html)
        record.primary_path = self._rel(primary)
        record.primary_sha256 = text_sha256(html)
        txt = dest_dir / f"{record.doc_id}.txt"
        _atomic_write_text(txt, text)
        record.text_path = self._rel(txt)

    # ---- ownership summaries (Phase 4b) ----
    def write_ownership_summary(self, record: FilingRecord, html: str, text: str) -> None:
        """Write a structured ownership summary (HTML primary + clean text).

        The record arrives pointing at the primary ``fetch_and_store``
        decomposed out of the submission -- ``<doc_id>.primary.xml`` for a Form
        4, ``.htm`` for some 13F wrappers. This summary supersedes it, so the
        superseded file is REMOVED as the pointer moves: leaving it behind broke
        the "every raw file is reachable from a manifest row" invariant once per
        ownership filing, which is to say ``verify`` exited 3 on every corpus
        ``ownership --write`` had ever touched, with no repair that could ever
        settle it. The cleaned text keeps the same ``<doc_id>.txt`` name and is
        simply overwritten.
        """
        dest_dir = self.raw_dir_for(record)
        superseded = record.primary_path
        primary = dest_dir / f"{record.doc_id}.primary.html"
        _atomic_write_text(primary, html)
        record.primary_path = self._rel(primary)
        txt = dest_dir / f"{record.doc_id}.txt"
        _atomic_write_text(txt, text)
        record.text_path = self._rel(txt)
        self._drop_superseded_primary(record, superseded, dest_dir)

    def _drop_superseded_primary(self, record: FilingRecord, superseded: str | None,
                                 dest_dir: Path) -> None:
        """Delete the decomposed primary a summary has just replaced.

        Deliberately narrow: only a path that is this record's OWN
        ``<doc_id>.primary.*`` in its own raw directory and is not the file just
        written. Anything else -- a legacy pointer, a hand-laid-out corpus, a
        pointer that escapes the data dir -- is left on disk, because deleting a
        file we cannot prove we wrote is worse than the orphan finding it would
        avoid. Best-effort on OSError for the same reason.
        """
        if not superseded or superseded == record.primary_path:
            return
        old = self.config.data_dir / superseded
        if old.parent != dest_dir or not old.name.startswith(f"{record.doc_id}.primary"):
            return
        try:
            old.unlink(missing_ok=True)
        except OSError:  # a read-only share, a vanished mount: an orphan, not a crash
            pass

    def write_ownership_table(self, cik: str, rows: Iterable[dict]) -> str:
        """Merge the normalized ownership rows into data/ownership/<cik>.jsonl.

        Grouped by :data:`OWNERSHIP_GROUP_KEY` (the accession), so a re-parsed
        filing replaces its own rows wholesale while every other filing already
        in the table survives -- an ``ownership --limit 2`` smoke test used to
        leave the issuer with two filings' worth of holdings (Rob-C8).
        """
        cik = normalize_cik(cik)
        path = self._write_table(self.config.ownership_dir / f"{cik}.jsonl", rows,
                                 key=group_key(OWNERSHIP_GROUP_KEY))
        return self._rel(path)

    # ---- coverage reports ----
    def write_coverage(self, path: Path, rows: Iterable[dict]) -> str:
        """Merge a coverage file instead of truncating it.

        All three coverage writers used to replace the whole file with the
        current run's rows -- two of them not even atomically -- so last night's
        evidence was destroyed by tonight's, an incremental run over a slice of
        the universe wiped the rest, and "was ok yesterday, source-error today"
        was unobservable (Rob-I14). Rows are keyed by :func:`coverage_key`, so a
        re-run of one entity replaces that entity's row and leaves every entity
        it did not touch exactly where it was.
        """
        return str(self._write_table(path, rows, key=coverage_key))

    # ---- stale F1 records (chantier 11) ----
    def stale_f1_records(self, cik: str, keep_doc_ids: Iterable[str], *,
                         since_year: int | None = None,
                         until_year: int | None = None) -> tuple[list[FilingRecord], int]:
        """``(stale, in_scope)``: the issuer's F1 records (F1 index) within the year scope whose
        doc_id the run did not produce, and how many F1 records the scope holds (the guard's
        base)."""
        keep = set(keep_doc_ids)
        scoped = [r for r in self.load_f1(cik).values()
                  if _in_years(r, since_year, until_year)]
        return [r for r in scoped if r.doc_id not in keep], len(scoped)

    def _f1_artefacts(self, record: FilingRecord) -> tuple[list[Path], str | None]:
        """The record's files, or why one of its paths may not be deleted.

        Every path must resolve under ``raw/<cik>/F1/`` and be named after the record: nothing
        else is F1's. A symlink is judged by its target, the file an unlink would really lose,
        and by its own place; both the link and its target are returned, so neither is left
        behind (no dangling link). Paths come back with their directories resolved.
        """
        cik = normalize_cik(record.cik)
        root = (self.config.raw_dir / cik / "F1").resolve()
        base = self.raw_dir_for(record)
        pointers = [p for p in (record.primary_path, record.text_path, record.pdf_path) if p]
        paths = [self.config.data_dir / p for p in pointers]
        paths += [base / f"{record.doc_id}{suffix}" for suffix in F1_ARTEFACT_SUFFIXES]

        def ours(p: Path) -> bool:
            return p.is_relative_to(root) and p.name.startswith(f"{record.doc_id}.")

        out: list[Path] = []
        for path in paths:
            place = Path(os.path.realpath(path.parent)) / path.name   # the link itself
            real = path.resolve()                                     # what it points at
            if not ours(real) or not ours(place):
                return [], (f"refusing to prune {record.doc_id}: {path} is not one of its "
                            f"artefacts under raw/{cik}/F1/")
            for p in (place, real):
                if p not in out:
                    out.append(p)
        return out, None

    def _rel_real(self, path: Path) -> str:
        """``path`` (directories already resolved) relative to the resolved data dir."""
        return os.path.relpath(path, self.config.data_dir.resolve())

    def prune_f1(self, cik: str, stale: Sequence[FilingRecord], kept: Sequence[FilingRecord], *,
                 dry_run: bool = True, run_id: str | None = None) -> F1PruneResult:
        """Remove stale F1 records: files, table groups, F1 index rows, then one log line each.

        The order makes a crash harmless: until the F1 index is rewritten the stale row is still
        there, so the next run finds it stale again and finishes (idempotent). After a crash or
        an OSError, the re-run's ``deleted_files`` (log and ``files``) hold only what that run
        deleted: what an earlier attempt removed is not logged again.

        Only records still in the issuer's F1 index are pruned (one already gone is skipped
        silently). A record of another issuer than ``cik``, one the caller also passed as kept,
        one with a path outside ``raw/<cik>/F1/`` or not named after it, or one whose file
        cannot be deleted keeps its row, is listed in ``refused`` and has an error item. An
        ``OSError`` appending the log, after the F1 index rewrite, does not undo the prune: the
        result stands and an error item names the doc_ids whose tombstones may be lost. A table
        group is dropped only when no F1 record that stays in the F1 index, and no ``kept``
        record, holds it (an accession change keeps its period).
        """
        cik = normalize_cik(cik)
        result = F1PruneResult()
        index = self.config.f1_index_file(cik)
        index_bad: list[tuple[int, str]] = []  # set aside before the index is rewritten
        manifest = self._read_records(index, f1=True, bad=index_bad)
        kept_ids = {r.doc_id for r in kept}
        doomed: list[tuple[FilingRecord, list[Path]]] = []
        for rec in stale:
            if normalize_cik(rec.cik) != cik:
                files, refusal = [], (f"refusing to prune {rec.doc_id}: its cik "
                                      f"{normalize_cik(rec.cik)} is not {cik}")
            elif rec.doc_id not in manifest:
                continue
            elif rec.doc_id in kept_ids:
                files, refusal = [], f"refusing to prune {rec.doc_id}: the run also keeps it"
            else:
                files, refusal = self._f1_artefacts(rec)
            if refusal:
                result.refused.append(rec.doc_id)
                result.errors.append({"source": "f1_prune", "context": cik,
                                      "doc_id": rec.doc_id, "error": refusal})
            else:
                doomed.append((rec, files))
        if not doomed:
            return result

        def present(path: Path) -> bool:
            return path.is_symlink() or path.is_file()

        table = self.config.financials_dir / f"{cik}.jsonl"
        if dry_run:
            result.records = [r for r, _ in doomed]
            result.files = [self._rel_real(p) for _, files in doomed for p in files if present(p)]
            result.table_groups = len(self._f1_groups_to_drop(table, manifest, result.records,
                                                              kept)[1])
            return result
        log: list[dict] = []
        for rec, files in doomed:
            deleted: list[str] = []
            try:
                for path in files:
                    if present(path):
                        path.unlink()
                        deleted.append(self._rel_real(path))
            except OSError as exc:
                result.files.extend(deleted)
                result.refused.append(rec.doc_id)
                result.errors.append({"source": "f1_prune", "context": cik, "doc_id": rec.doc_id,
                                      "error": f"{type(exc).__name__}: {exc}"})
                continue
            result.records.append(rec)
            result.files.extend(deleted)
            log.append({"cik": cik, "doc_id": rec.doc_id,
                        "period_of_report": _iso(rec.period_of_report), "frequency": rec.frequency,
                        "accession": rec.accession, "filing_date": _iso(rec.filing_date),
                        "sha256": rec.primary_sha256, "deleted_files": deleted})
        if not result.records:
            return result
        table_bad: list[tuple[int, str]] = []
        rows, drop = self._f1_groups_to_drop(table, manifest, result.records, kept,
                                             bad=table_bad)
        result.table_groups = len(drop)
        if drop:
            remaining = [r for r in rows
                         if not (r.get("source") == "sec"
                                 and _row_f1_group(r) in drop)]
            self._set_aside(table, table_bad)
            if remaining:
                _atomic_write_text(table, _jsonl(remaining),
                                   durable=self.config.durable_records)
            else:
                table.unlink()
        pruned = {r.doc_id for r in result.records}
        self._set_aside(index, index_bad)
        self._write_f1(cik, [r for i, r in manifest.items() if i not in pruned])
        try:
            self._log_pruned(log, run_id=run_id)
        except OSError as exc:
            # The records are gone already: the prune stands, only its tombstones are lost.
            lost = [row["doc_id"] for row in log]
            result.errors.append({
                "source": "f1_prune", "context": cik, "doc_ids": lost,
                "error": f"pruned, but the f1_pruned.jsonl tombstones of {', '.join(lost)} "
                         f"may be lost: {type(exc).__name__}: {exc}"})
        return result

    def _f1_groups_to_drop(self, table: Path, manifest: dict[str, FilingRecord],
                           pruned: Sequence[FilingRecord], kept: Sequence[FilingRecord],
                           *, bad: list[tuple[int, str]] | None = None
                           ) -> tuple[list[dict], set[tuple]]:
        """The table's rows, and the ``sec`` groups of ``pruned`` that the table holds and no
        F1 record staying in the F1 index (``manifest``, nor a ``kept`` one) still holds."""
        gone = {r.doc_id for r in pruned}
        held = {_f1_group(r) for r in manifest.values()
                if r.form_type is FormType.F1 and r.doc_id not in gone}
        held |= {_f1_group(r) for r in kept}
        candidates = {_f1_group(r) for r in pruned} - held
        rows = self._read_table(table, bad)
        present = {_row_f1_group(r) for r in rows if r.get("source") == "sec"}
        return rows, candidates & present

    def _log_pruned(self, rows: list[dict], *, run_id: str | None) -> None:
        """Append the tombstones: what was pruned, when, by which run."""
        path = self.config.f1_prune_log_path
        path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat()
        with path.open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps({"ts": now, "run_id": run_id, **row}, ensure_ascii=False) + "\n")

    # ---- discovery errors ----
    def record_errors(self, errors: Iterable[dict], *, run_id: str | None = None) -> int:
        """Append discovery errors to the audit trail. Returns count written.

        Every row is stamped with ``ts`` (ISO-8601 UTC) and, when the caller
        knows it, the ``run_id`` of the run that hit the error — so a dead source
        in the trail can be tied back to its run report in ``runs.jsonl``. Rows
        that already carry either key keep their own value; nothing else is
        rewritten.
        """
        errors = list(errors)
        if not errors:
            return 0
        path = self.config.discovery_errors_path
        path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat()
        with path.open("a", encoding="utf-8") as fh:
            for err in errors:
                row = dict(err)
                row.setdefault("ts", now)
                if run_id is not None:
                    row.setdefault("run_id", run_id)
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return len(errors)
