"""Discovery orchestration with idempotent convergence.

Parallels ``cb_corpus.pipeline.run``. For each issuer in the universe, discover
filings (metadata only — downloads land in Phase 2) and merge them into the
per-issuer manifest. Multi-round crawling repeats until a round adds/updates
nothing and produces no new errors, matching cb_corpus's convergence contract.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date

from .config import Config, normalize_cik
from .entity import EntityRegistry
from .financials import DERIVED_NOTE, normalized_rows, render_summary_html
from .http import Fetcher
from .models import FilingRecord, IdentityCollisionError
from .ownership import (
    find_ownership_doc,
    form345_rows,
    form345_text,
    parse_13f,
    parse_form345,
    render_13f_html,
    render_form345_html,
    submission_filed_date,
    thirteenf_rows,
    thirteenf_text,
    thirteenf_value_unit,
)
from .sources.edgar_submissions import EdgarSubmissions
from .opendata.statements import refresh_statements
from .sources.edgar_xbrl import EdgarXBRL
from .storage import SaveStats, ShrinkGuardError, Storage
from .taxonomy import FULL_SCOPE, FormType


def _in_period(
    rec: FilingRecord,
    year_min: int | None,
    year_max: int | None,
    since: date | None,
    until: date | None,
) -> bool:
    """True if a record falls within the requested year/date window (all bounds AND-ed)."""
    y, d = rec.year, rec.filing_date
    if year_min is not None and (y is None or y < year_min):
        return False
    if year_max is not None and (y is None or y > year_max):
        return False
    if since is not None and (d is None or d < since):
        return False
    if until is not None and (d is None or d > until):
        return False
    return True


@dataclass
class RunReport:
    """Aggregate outcome of a discovery run."""

    rounds: int = 0
    issuers: int = 0
    stats: SaveStats = field(default_factory=SaveStats)
    errors: list[dict] = field(default_factory=list)


def discover_universe(
    ciks: Iterable[str],
    *,
    scope: Sequence[FormType] = FULL_SCOPE,
    since: date | None = None,
    dry_run: bool = True,
    max_rounds: int = 1,
    config: Config | None = None,
    fetcher: Fetcher | None = None,
    storage: Storage | None = None,
    entities: EntityRegistry | None = None,
    run_id: str | None = None,
) -> RunReport:
    """Discover filings for every CIK and merge into manifests.

    Idempotent: re-running with the same inputs converges (no changes). With
    ``dry_run=True`` nothing is persisted but the report reflects what would
    change.

    If an :class:`EntityRegistry` is supplied (or one exists on disk), the input
    CIKs are expanded through the alias/successor map so a single issuer pulls
    every CIK of its economic entity (e.g. Alphabet also crawls Google's old
    CIK), and each record is stamped with its ``entity_id``.

    ``run_id`` (here and on every other entry point in this module) stamps the
    rows appended to ``discovery_errors.jsonl`` so a trail row can be joined
    back to the run report that recorded it.
    """
    config = config or Config()
    fetcher = fetcher or Fetcher(config)
    storage = storage or Storage(config)
    if entities is None:
        entities = EntityRegistry(config).load()

    cik_list = entities.expand_all(ciks)

    report = RunReport(issuers=len(cik_list))
    for round_no in range(1, max_rounds + 1):
        report.rounds = round_no
        round_stats = SaveStats()
        round_errors: list[dict] = []

        for cik in cik_list:
            source = EdgarSubmissions(fetcher=fetcher, config=config)
            records = list(source.discover(cik, scope=scope, since=since))
            entity_id = entities.entity_id_for(cik)
            if entity_id:
                for rec in records:
                    rec.entity_id = entity_id
            round_stats += storage.save_records(records, dry_run=dry_run)
            round_errors.extend(source.errors)

        report.stats += round_stats
        if round_errors:
            report.errors.extend(round_errors)
            if not dry_run:
                storage.record_errors(round_errors, run_id=run_id)

        # Converged: a round changed nothing and hit no errors.
        if round_stats.added == 0 and round_stats.updated == 0 and not round_errors:
            break

    return report


@dataclass
class DownloadReport:
    """Aggregate outcome of a download run."""

    downloaded: int = 0
    repaired: int = 0        # half-processed documents re-derived from disk
    would_repair: int = 0    # dry run: documents that WOULD be repaired
    skipped: int = 0
    empty: int = 0
    errors: int = 0
    bytes: int = 0
    error_items: list[dict] = field(default_factory=list)


def download_universe(
    ciks: Iterable[str],
    *,
    scope: Sequence[FormType] | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    since: date | None = None,
    until: date | None = None,
    dry_run: bool = True,
    overwrite: bool = False,
    limit: int | None = None,
    config: Config | None = None,
    fetcher: Fetcher | None = None,
    storage: Storage | None = None,
    run_id: str | None = None,
) -> DownloadReport:
    """Download + decompose filings already present in the issuers' manifests.

    Reads each issuer's manifest, fetches the complete submission for each record
    (optionally filtered by ``scope`` and a year/date window), decomposes it, and
    persists the updated record. Idempotent: already-downloaded filings are
    skipped.

    ``limit`` caps the number of *new downloads* across the run and nothing
    else: repairs are not capped by ``--limit`` (they cost no network -- they
    re-derive artefacts from bytes already on disk), so a limited run walks the
    whole selection and converges every half-processed document in it.
    ``DownloadReport.repaired`` reports them, and they stay counted in
    ``docs_new`` because a repair adopts bytes that were previously unusable.
    ``limit=0`` is therefore the download-free convergence pass: it repairs
    everything on disk and fetches nothing.
    """
    config = config or Config()
    fetcher = fetcher or Fetcher(config)
    storage = storage or Storage(config)
    scope_set = set(scope) if scope else None

    report = DownloadReport()
    for cik in ciks:
        manifest = storage.load_manifest(cik)
        records = [
            r for r in manifest.values()
            if (scope_set is None or r.form_type in scope_set)
            and _in_period(r, year_min, year_max, since, until)
        ]
        records.sort(key=lambda r: (r.filing_date or date.min), reverse=True)

        touched = []
        for rec in records:
            # Only `downloaded` is weighed against the limit: a repair costs no
            # network, so capping it would leave documents half-processed for no
            # gain (see the docstring). Past the cap the walk therefore CONTINUES
            # -- it used to `break`, which made the documented contract false and
            # made `--limit 0` (the download-free adoption pass) a no-op. A
            # dry-run probe decides: only `would-repair` earns the real call, so
            # nothing behind the cap can reach the network.
            if limit is not None and report.downloaded >= limit:
                probe = storage.fetch_and_store(rec, fetcher, dry_run=True,
                                                overwrite=overwrite)
                if probe.status != "would-repair":
                    continue
            res = storage.fetch_and_store(rec, fetcher, dry_run=dry_run, overwrite=overwrite)
            touched.append(rec)
            if res.status == "downloaded":
                report.downloaded += 1
                report.bytes += res.bytes
            elif res.status == "repaired":
                report.repaired += 1
            elif res.status == "would-repair":
                report.would_repair += 1
            elif res.status == "skipped":
                report.skipped += 1
            elif res.status == "error":
                report.errors += 1
                report.error_items.append(
                    {"source": "download", "context": rec.doc_id, "url": rec.submission_url, "error": res.error}
                )

        if not dry_run and touched:
            storage.save_records(touched, dry_run=False)

    if not dry_run and report.error_items:
        storage.record_errors(report.error_items, run_id=run_id)
    return report


@dataclass
class RenderReport:
    """Aggregate outcome of a PDF-render run."""

    rendered: int = 0
    would_render: int = 0
    skipped: int = 0
    no_primary: int = 0
    errors: int = 0
    error_items: list[dict] = field(default_factory=list)


def render_universe(
    ciks: Iterable[str],
    *,
    renderer=None,
    scope: Sequence[FormType] | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    since: date | None = None,
    until: date | None = None,
    dry_run: bool = True,
    overwrite: bool = False,
    limit: int | None = None,
    config: Config | None = None,
    storage: Storage | None = None,
    run_id: str | None = None,
) -> RenderReport:
    """Render downloaded primary documents to PDF (separate batch).

    Walks each issuer's manifest and renders the primary document of every
    record that has been downloaded (Phase 2) but not yet rendered. ``renderer``
    defaults to a headless-Chrome renderer; pass one explicitly to override (or
    in tests). ``limit`` caps the number of *new* renders. Idempotent.
    """
    config = config or Config()
    storage = storage or Storage(config)
    scope_set = set(scope) if scope else None

    if renderer is None and not dry_run:
        # Imported lazily so dry-runs / tests don't require Chrome.
        from .render import make_chrome_renderer

        renderer = make_chrome_renderer()

    report = RenderReport()
    for cik in ciks:
        manifest = storage.load_manifest(cik)
        records = [
            r for r in manifest.values()
            if (scope_set is None or r.form_type in scope_set)
            and _in_period(r, year_min, year_max, since, until)
        ]
        records.sort(key=lambda r: (r.filing_date or date.min), reverse=True)

        touched = []
        for rec in records:
            if limit is not None and report.rendered >= limit:
                break
            res = storage.render_record(rec, renderer, dry_run=dry_run, overwrite=overwrite)
            touched.append(rec)
            if res.status == "rendered":
                report.rendered += 1
            elif res.status == "would-render":
                report.would_render += 1
            elif res.status == "skipped":
                report.skipped += 1
            elif res.status == "no-primary":
                report.no_primary += 1
            elif res.status == "error":
                report.errors += 1
                report.error_items.append(
                    {"source": "render", "context": rec.doc_id,
                     "url": rec.primary_doc_url, "error": res.error}
                )

        if not dry_run and touched:
            storage.save_records(touched, dry_run=False)

    if not dry_run and report.error_items:
        storage.record_errors(report.error_items, run_id=run_id)
    return report


@dataclass
class FinancialsReport:
    """Aggregate outcome of an XBRL financials run."""

    issuers: int = 0
    periods: int = 0
    stats: SaveStats = field(default_factory=SaveStats)
    errors: list[dict] = field(default_factory=list)
    coverage: Counter = field(default_factory=Counter)
    # Stale F1 records (chantier 11): pruned with --write, would_prune in a dry run; issuers
    # refused by the f1_prune_max_fraction guard, and issuers not read cleanly (never pruned).
    pruned: int = 0
    would_prune: int = 0
    prune_refused: int = 0
    prune_skipped: int = 0
    # Records prune_f1 refused inside an issuer it did prune (a path or name check, another
    # cik, a failed delete): each keeps its manifest row and has an error item.
    records_refused: int = 0
    pruned_files: int = 0
    pruned_table_groups: int = 0
    prune_by_issuer: dict[str, int] = field(default_factory=dict)
    prune_refused_by_issuer: dict[str, int] = field(default_factory=dict)   # cik -> stale count

    @property
    def prune_summary(self) -> dict:
        return {"pruned": self.pruned, "would_prune": self.would_prune,
                "refused": self.prune_refused, "skipped": self.prune_skipped,
                "records_refused": self.records_refused,
                "files": self.pruned_files, "table_groups": self.pruned_table_groups,
                "by_issuer": dict(sorted(self.prune_by_issuer.items())),
                "refused_by_issuer": dict(sorted(self.prune_refused_by_issuer.items()))}


def fetch_financials(
    ciks: Iterable[str],
    *,
    since_year: int | None = None,
    until_year: int | None = None,
    dry_run: bool = True,
    config: Config | None = None,
    fetcher: Fetcher | None = None,
    storage: Storage | None = None,
    run_id: str | None = None,
    prune: bool = True,
) -> FinancialsReport:
    """Build per-period XBRL financial summaries (family F1) into the F1 index.

    For each issuer: fetch company facts, group into one summary per reporting
    period (annual/quarterly), and emit an F1 ``FilingRecord`` per period with the
    period's **publication date**. Persists the raw company-facts JSON (canonical),
    a normalized facts table, and an HTML summary + text per period. F1 is not a vault
    document (latest-filed values, never point-in-time: chantier 4), so its records live in
    the F1 index, which neither the vault nor ``render_universe`` reads; the raw JSON
    preserves exhaustivity.

    If two of an issuer's period summaries compute the same ``doc_id`` -- which
    would overwrite one period's summary with another's -- THAT issuer is skipped
    without writing anything and recorded as an error item in the report, rather
    than being deduped away silently (DI-C2) or aborting the whole run: the other
    issuers still produce, and the exit-code doctrine
    (:meth:`runreport.RunReport.finish`) decides what the run is worth. A write
    the no-shrink guard refuses (:class:`storage.ShrinkGuardError`, reachable
    under ``--replace``) is handled the same way: that issuer's remaining writes
    are skipped and reported, the run goes on.

    A companyfacts document naming another cik is never filed under the requested one:
    the issuer is skipped with an error item, nothing written, nothing pruned.

    With ``prune`` (the default), an issuer read cleanly -- companyfacts fetched, no error
    item for it, statement positions present and non-empty (unless
    ``f1_prune_requires_statements`` is off) and no ``sec_statements`` error for the run --
    loses the F1 records within the run's year scope that this run no longer produces (an accession change, a vanished
    period, no summary left at all): their table groups, files and manifest rows, each
    logged to ``f1_pruned.jsonl``. A dry run only counts them (``would_prune``). An issuer
    whose stale share exceeds ``f1_prune_max_fraction`` is refused with an error item
    (``--allow-shrink`` lifts it); one not read cleanly is counted ``prune_skipped``. An
    issuer whose companyfacts hold no summary is still read (nothing is written for it)
    so that its leftovers can be pruned -- but only if the payload is a real companyfacts
    document (a non-empty ``facts`` dict): an error body is not a clean read.

    The guard's base is the issuer's in-scope F1 records BEFORE this run saves its own, so
    a dry run and a write of the same data decide alike; the stale set is taken at the same
    moment, the prune itself comes after the writes.
    """
    config = config or Config()
    fetcher = fetcher or Fetcher(config)
    storage = storage or Storage(config)
    # A CIK listed twice (or spelt two ways) is one issuer: read and counted once.
    cik_list = list(dict.fromkeys(normalize_cik(c) for c in ciks))

    report = FinancialsReport(issuers=len(cik_list))
    statements_ok = True
    if not dry_run:
        for err in refresh_statements(cik_list, config=config, fetcher=fetcher).errors:
            statements_ok = False
            report.errors.append({"source": "sec_statements", "context": "bulk files", "error": err})
    for cik in cik_list:
        source = EdgarXBRL(fetcher=fetcher, config=config)
        facts, summaries = source.period_summaries(
            cik, since_year=since_year, until_year=until_year)
        report.errors.extend(source.errors)
        if facts and not _companyfacts_is_own(cik, facts):
            # Another issuer's document (or an unreadable cik) must not be filed under this
            # one: nothing is written, nothing is pruned, its coverage is not counted.
            report.errors.append({"source": "edgar_xbrl", "context": cik,
                                  "error": _foreign_companyfacts(cik, facts)})
            if prune:
                report.prune_skipped += 1
            continue
        report.coverage.update(source.coverage)
        if not facts:
            if prune:
                report.prune_skipped += 1
            continue
        # ``source.coverage`` is this issuer's alone (a fresh EdgarXBRL per issuer). An empty
        # statements file reads like a missing one: no positions, a degraded selection.
        clean = statements_ok and not source.errors and (
            not config.f1_prune_requires_statements
            or not (source.coverage.get("statements_missing")
                    or source.coverage.get("statements_empty"))) and (
            bool(summaries) or _companyfacts_is_whole(cik, facts))

        records: list[FilingRecord] = []
        rows: list[dict] = []
        for ps in summaries:
            rec = FilingRecord(
                cik=cik, form_type=FormType.F1,
                sec_form=f"{ps.sec_form}/XBRL", accession=ps.accession,
                title=f"{ps.company} — {ps.period_label} financial summary",
                company=ps.company, company_current=ps.company_current,
                filing_date=ps.publication_date, period_of_report=ps.period_end,
                frequency=ps.frequency, provenance="edgar_xbrl",
            )
            records.append(rec)
            rows.extend(normalized_rows(cik, ps))

        # Identity is checked BEFORE anything is written: the summaries are named
        # by doc_id on disk and keyed by doc_id in the manifest, so two records
        # sharing an id silently overwrite one fiscal year with another (DI-C2).
        # The previous code wrote each summary inside the loop above, which
        # destroyed the artefact before any check could see the clash.
        try:
            _assert_unique_doc_ids(cik, records)
        except IdentityCollisionError as exc:
            # Fail loud, write nothing -- for THIS issuer only. A corrupt issuer
            # must not cost the run its other issuers' work.
            report.errors.append({"source": "edgar_xbrl", "context": normalize_cik(cik),
                                  "doc_ids": exc.doc_ids, "error": str(exc)})
            if prune:
                report.prune_skipped += 1
            continue

        # Stale set and guard base come from the F1 index as it stood BEFORE this run's
        # writes: a write would otherwise count its own new records in the base (an
        # accession change makes 1 of 11, not 1 of 10) and decide unlike the dry run.
        stale = in_scope = None
        if prune and clean:
            stale, in_scope = storage.stale_f1_records(
                cik, (r.doc_id for r in records), since_year=since_year, until_year=until_year)

        report.periods += len(records)
        try:
            if not dry_run and records:
                for rec, ps in zip(records, summaries, strict=True):
                    storage.write_financial_summary(rec, render_summary_html(ps),
                                                    _summary_text(ps))
                storage.store_companyfacts(cik, facts)
                storage.write_financials_table(cik, rows)
            report.stats += storage.save_f1(records, dry_run=dry_run)
        except ShrinkGuardError as exc:
            # A tripped no-shrink guard is one issuer's refused write, not the
            # run's death (same doctrine as the identity collision above): the
            # issuer's remaining writes are skipped, the error is reported, and
            # the other issuers still produce.
            report.errors.append({"source": "edgar_xbrl", "context": normalize_cik(cik),
                                  "error": str(exc)})
            if prune:
                report.prune_skipped += 1
            continue
        if prune:
            if clean:
                _prune_stale_f1(storage, cik, records, stale, in_scope, dry_run=dry_run,
                                config=config, report=report, run_id=run_id)
            else:
                report.prune_skipped += 1

    if not dry_run and report.errors:
        storage.record_errors(report.errors, run_id=run_id)
    return report


def _companyfacts_is_own(cik: str, facts) -> bool:
    """Whether a companyfacts payload is ``cik``'s: it names that cik, or none. A payload
    naming another (or an unreadable) cik is never a clean read, summaries or not."""
    if not isinstance(facts, dict) or "cik" not in facts:
        return True
    try:
        return normalize_cik(facts["cik"]) == normalize_cik(cik)
    except ValueError:
        return False


def _foreign_companyfacts(cik: str, facts: dict) -> str:
    """The error of a companyfacts payload that is not ``cik``'s."""
    try:
        named = normalize_cik(facts["cik"])
    except ValueError:
        return f"{cik}: companyfacts carries an unreadable cik {facts['cik']!r}; nothing written"
    return f"{cik}: companyfacts names cik {named}, not this issuer; nothing written"


def _companyfacts_is_whole(cik: str, facts) -> bool:
    """Whether a companyfacts payload is a real document: a non-empty ``facts`` dict (its cik
    is checked before, by :func:`_companyfacts_is_own`). An issuer with no summary is a clean
    read only on such a payload (an error body would otherwise prune it whole)."""
    return (isinstance(facts, dict) and isinstance(facts.get("facts"), dict)
            and bool(facts["facts"]))


def _prune_stale_f1(storage: Storage, cik: str, records: Sequence[FilingRecord],
                    stale: Sequence[FilingRecord], in_scope: int, *, dry_run: bool,
                    config: Config, report: FinancialsReport, run_id: str | None) -> None:
    """Prune one cleanly read issuer's F1 records the run did not produce (spec §3).

    ``stale`` and ``in_scope`` were taken from the manifest before the run's writes (the
    guard's base). An ``OSError`` from the prune (manifest or table rewrite) is that issuer's
    error item, not the run's death: its stale rows stay, the next run finds them again.
    """
    cik = normalize_cik(cik)
    if not stale:
        return
    if len(stale) > in_scope * config.f1_prune_max_fraction:
        report.prune_refused += 1
        report.prune_refused_by_issuer[cik] = len(stale)
        report.errors.append({
            "source": "f1_prune", "context": cik,
            "error": f"{cik}: refusing to prune {len(stale)} of {in_scope} F1 record(s) "
                     f"(f1_prune_max_fraction={config.f1_prune_max_fraction}). "
                     "Re-run with --allow-shrink to force."})
        return
    try:
        res = storage.prune_f1(cik, stale, records, dry_run=dry_run, run_id=run_id)
    except OSError as exc:
        report.errors.append({"source": "f1_prune", "context": cik,
                              "error": f"{type(exc).__name__}: {exc}"})
        return
    report.errors.extend(res.errors)
    report.records_refused += len(res.refused)
    if dry_run:
        report.would_prune += len(res.records)
    else:
        report.pruned += len(res.records)
    report.pruned_files += len(res.files)
    report.pruned_table_groups += res.table_groups
    if res.records:
        report.prune_by_issuer[cik] = len(res.records)


def _assert_unique_doc_ids(cik: str, records: Sequence[FilingRecord]) -> None:
    """Raise :class:`IdentityCollisionError` if two records share a ``doc_id``.

    A shared id means one record's artefact overwrites the other's on disk and
    its manifest row, so the clash must never be deduped away silently (DI-C2).
    """
    ids = [r.doc_id for r in records]
    if len(set(ids)) == len(ids):
        return
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    raise IdentityCollisionError(
        f"{normalize_cik(cik)}: {len(ids) - len(set(ids))} colliding doc_id(s) among "
        f"{len(ids)} period summaries ({duplicates[:5]}). A collision "
        f"silently overwrites a fiscal year's summary and must fail loudly.",
        doc_ids=duplicates)


def _summary_text(ps) -> str:
    """Plain-text rendering of a period summary (text fallback for the RAG)."""
    lines = [f"{ps.company} — {ps.period_label} financial summary",
             f"Period ending {ps.period_end} ({ps.frequency}); "
             f"published (filed) {ps.publication_date}; "
             f"source {ps.sec_form} accession {ps.accession}", ""]
    if any(v.get("derived") is not None for v in ps.values.values()):
        lines += [f"Note: {DERIVED_NOTE} (formula shown after the value).", ""]
    for v in ps.values.values():
        formula = v.get("derived")
        suffix = f" (derived: {formula})" if formula is not None else ""
        lines.append(f"{v['label']}: {v['value']} {v['unit']}{suffix}")
    derived = ps.derived
    if derived:
        from .concepts.quarters import metrics_from_derived

        marks = metrics_from_derived(ps)
        lines += ["", "Derived metrics:"]
        lines += [f"{v['label']}: {v['value']} {v['unit']}"
                  f"{' (from derived values)' if k in marks else ''}"
                  for k, v in derived.items()]
    return "\n".join(lines)


@dataclass
class OwnershipReport:
    """Aggregate outcome of an ownership (family E) run."""

    issuers: int = 0
    downloaded: int = 0
    would_download: int = 0   # dry run: filings that WOULD be downloaded
    repaired: int = 0         # half-processed submissions re-derived from disk
    would_repair: int = 0     # dry run: submissions that WOULD be repaired
    parsed_insider: int = 0   # E1 Form 3/4/5
    parsed_13f: int = 0       # E2 13F-HR
    passthrough: int = 0      # E3 SC 13D/G (narrative, generic text)
    errors: int = 0
    error_items: list[dict] = field(default_factory=list)


_OWNERSHIP_SCOPE = (FormType.E1, FormType.E2, FormType.E3)


def process_ownership(
    ciks: Iterable[str],
    *,
    scope: Sequence[FormType] | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    since: date | None = None,
    until: date | None = None,
    dry_run: bool = True,
    overwrite: bool = False,
    limit: int | None = None,
    config: Config | None = None,
    fetcher: Fetcher | None = None,
    storage: Storage | None = None,
    run_id: str | None = None,
) -> OwnershipReport:
    """Download + structure ownership filings already discovered in the manifests.

    Operates on family-E records (run ``discover --forms E --write`` first).
    Downloads each complete submission (canonical), then for Form 3/4/5 (E1) and
    13F (E2) parses the structured XML into a readable summary (overriding the
    poor raw-XML text) and appends normalized rows to ``data/ownership/<cik>.jsonl``.
    SC 13D/G (E3) keep the generic narrative text. Idempotent; ``limit`` caps new
    downloads and nothing else (curated tier is the default usage): repairs cost
    no network and are never capped, so ``limit=0`` is a download-free pass that
    converges -- and finally parses -- every half-processed filing on disk.
    """
    config = config or Config()
    fetcher = fetcher or Fetcher(config)
    storage = storage or Storage(config)
    scope_set = set(scope) if scope else set(_OWNERSHIP_SCOPE)

    report = OwnershipReport()
    cik_list = list(ciks)
    report.issuers = len(cik_list)

    for cik in cik_list:
        manifest = storage.load_manifest(cik)
        records = [
            r for r in manifest.values()
            if r.form_type in scope_set
            and _in_period(r, year_min, year_max, since, until)
        ]
        records.sort(key=lambda r: (r.filing_date or date.min), reverse=True)

        touched: list[FilingRecord] = []
        rows: list[dict] = []
        for rec in records:
            # As in ``download_universe``: the cap is on NEW DOWNLOADS, so the
            # walk continues past it and only a repair (no network) is allowed
            # through. A ``break`` here left every half-processed filing behind
            # the cap without ownership rows, run after run.
            if limit is not None and report.downloaded >= limit:
                probe = storage.fetch_and_store(rec, fetcher, dry_run=True,
                                                overwrite=overwrite)
                if probe.status != "would-repair":
                    continue
            res = storage.fetch_and_store(rec, fetcher, dry_run=dry_run, overwrite=overwrite)
            touched.append(rec)
            if res.status == "error":
                report.errors += 1
                report.error_items.append(
                    {"source": "ownership", "context": rec.doc_id,
                     "url": rec.submission_url, "error": res.error})
                continue
            if res.status == "downloaded":
                report.downloaded += 1
            elif res.status == "would-download":
                report.would_download += 1
            elif res.status == "repaired":
                report.repaired += 1
            elif res.status == "would-repair":
                report.would_repair += 1
            if dry_run or not rec.submission_path:
                continue

            raw = (config.data_dir / rec.submission_path).read_text(encoding="utf-8", errors="replace")
            if rec.form_type is FormType.E1:
                xml = find_ownership_doc(raw, "E1")
                filing = parse_form345(xml) if xml else None
                if filing:
                    storage.write_ownership_summary(
                        rec, render_form345_html(filing), form345_text(filing))
                    rows.extend(form345_rows(rec.cik, rec.accession, filing))
                    report.parsed_insider += 1
            elif rec.form_type is FormType.E2:
                xml = find_ownership_doc(raw, "E2")
                if xml:
                    holdings, agg = parse_13f(xml)
                    # No manifest date: the submission's own header still dates it.
                    filed = rec.filing_date or submission_filed_date(raw)
                    unit = thirteenf_value_unit(filed, rec.period_of_report)
                    agg["value_unit"] = unit
                    rep = (rec.period_of_report or rec.filing_date)
                    rep_str = rep.isoformat() if rep else ""
                    storage.write_ownership_summary(
                        rec,
                        render_13f_html(holdings, agg, filer=rec.company or rec.cik, report=rep_str),
                        thirteenf_text(holdings, agg, filer=rec.company or rec.cik, report=rep_str))
                    rows.extend(thirteenf_rows(rec.cik, rec.accession, holdings,
                                               value_unit=unit))
                    report.parsed_13f += 1
            else:  # E3 narrative — generic text from fetch_and_store is kept
                report.passthrough += 1

        if not dry_run:
            try:
                if touched:
                    storage.save_records(touched, dry_run=False)
                if rows:
                    storage.write_ownership_table(cik, rows)
            except ShrinkGuardError as exc:
                # This issuer's refused write, not the run's death: the guard
                # only fires under ``--replace``, and an uncaught refusal on the
                # first issuer used to cost every issuer behind it -- including
                # the error trail, written after the loop. Same doctrine as the
                # F1 IdentityCollisionError above.
                report.errors += 1
                report.error_items.append(
                    {"source": "ownership", "context": normalize_cik(cik),
                     "error": str(exc)})

    if not dry_run and report.error_items:
        storage.record_errors(report.error_items, run_id=run_id)
    return report
