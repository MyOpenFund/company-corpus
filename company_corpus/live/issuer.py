"""One issuer's four store tables, computed live from SEC responses (no corpus, no store).

The rows come from the producer's own row functions through ``opendata.batches.issuer_rows``,
and the tables from the open-data-store contract schemas through ``contract_table``, exactly as
``store-batches`` builds them: the selection gives the same numbers on both. No corpus manifest
exists here, so ``manifest_doc_ids`` is empty and every row counts ``filing_not_in_manifest``
(kept in ``counters``, inert).

Statement positions are rebuilt per filing (``filing_positions``) for the report forms of
``POSITIONS_FORMS`` whose ``report_date`` falls in the window, and ordered like the FSDS file
``statements`` writes. In ``issuer_tables`` a filing whose files stay unreachable
(``SecUnavailable``), vanish (``SecNotFound``) or get another HTTP error (``SecHttpError``) counts
``positions:fetch_failed`` and has no positions of its own: the selection borrows those of an
earlier filing. ``SecRefused`` and ``SecContactMissing`` concern every request and propagate.

``statement_positions`` is the one entry point for the positions of chosen filings (a window, or
named accessions) as a typed ``filing_statements`` table; it fails by default when the SEC is down
(:func:`~company_corpus.live.sec.is_sec_down`) instead of leaving the filing blind.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

import pyarrow as pa

from ..config import Config, normalize_cik
from ..opendata.batches import contract_table, contracts_api, has_column, issuer_rows
from ..opendata.statements import statement_rows
from ..opendata.submissions import acceptance_times
from ..sources.edgar_xbrl import COMPANYFACTS_URL
from .filings import FilingRef, fetch_submissions, list_filings
from .positions import filing_positions
from .sec import SecGet, SecHttpError, SecNotFound, SecUnavailable, is_sec_down

#: Forms whose statement positions are rebuilt (their ``/A`` amendments included).
POSITIONS_FORMS: tuple[str, ...] = ("10-K", "10-Q", "20-F", "40-F")


@dataclass
class IssuerTables:
    cik: str
    entity_observations: pa.Table
    fundamentals: pa.Table
    filings: pa.Table
    filing_statements: pa.Table
    latest_filing: FilingRef | None
    counters: Counter


#: What ``statement_positions`` does when the SEC is down for one filing.
OnSecDown = Literal["raise", "blind"]


@dataclass
class StatementPositions:
    """The positions of the selected filings as one ``filing_statements`` table."""
    #: ``filing_statements``, typed by the open-data-store contract, in the FSDS file's order.
    table: object
    #: ``positions:*`` and the ``statement_rows`` counters (``filing_not_in_manifest``...).
    counters: Counter = field(default_factory=Counter)
    #: The accessions selected (in ``forms``, in the archive), in ``list_filings`` order.
    selected: list[str] = field(default_factory=list)
    #: accession -> why a selected filing has no positions (``"positions:fetch_failed
    #: SecHttpError 410"``, ``"positions:no_index"``...).
    blind: dict[str, str] = field(default_factory=dict)


def _fetch_failed(exc: Exception) -> str:
    status = getattr(exc, "status", None)
    return "positions:fetch_failed " + type(exc).__name__ + (f" {status}" if status else "")


def _positions(archive, sec: SecGet, *, forms: Collection[str], period_from: date | None,
               period_to: date | None, counters: Counter, accessions: Collection[str] | None = None,
               on_sec_down: OnSecDown = "blind", max_schemas: int | None = None,
               selected: list[str] | None = None, blind: dict[str, str] | None = None
               ) -> list[dict]:
    """The sorted position rows of the filings in ``forms`` (the window, or ``accessions``).

    ``selected`` and ``blind`` (when given) collect the accessions taken and why one has no
    positions. ``filing_positions`` is looked up in this module, so tests can replace it."""
    refs = list_filings(archive, forms=forms, period_from=period_from, period_to=period_to)
    if accessions is not None:
        wanted = set(accessions)
        refs = [r for r in refs if r.accession in wanted]
    kw = {} if max_schemas is None else {"max_schemas": max_schemas}
    rows: list[dict] = []
    for ref in refs:
        if selected is not None:
            selected.append(ref.accession)
        before = Counter(counters)
        try:
            got = filing_positions(ref, sec, counters=counters, **kw)
        except (SecUnavailable, SecNotFound, SecHttpError) as exc:
            if on_sec_down == "raise" and is_sec_down(exc):
                exc.accession = ref.accession  # for the caller's log; the message holds a URL
                raise
            counters["positions:fetch_failed"] += 1
            if blind is not None:
                blind[ref.accession] = _fetch_failed(exc)
            continue
        if not got and blind is not None:
            new = sorted(k for k in counters if k.startswith("positions:")
                         and counters[k] > before[k] and k != "positions:seen")
            blind[ref.accession] = ", ".join(new) or "positions:none"
        rows.extend(got)
    rows.sort(key=lambda r: (r["accn"], r["statement"], r["tag"]))  # the order ``_extract`` writes
    return rows


def statement_positions(archive, sec: SecGet, *, config: Config, now: datetime,
                        accessions: Collection[str] | None = None,
                        period_from: date | None = None, period_to: date | None = None,
                        forms: Collection[str] = POSITIONS_FORMS,
                        on_sec_down: OnSecDown = "raise",
                        max_schemas: int = 4) -> StatementPositions:
    """The statement positions of chosen filings of ``archive``'s issuer, as the
    ``filing_statements`` table ``issuer_tables`` builds (same rows, same order).

    Selection: exactly ``accessions`` among the filings in ``forms`` (unknown ones are skipped;
    an empty set selects nothing), else the report-date window ``period_from``-``period_to``
    (``None`` on both sides: the whole history). ``accessions`` with a period is a
    ``ValueError``. ``forms=()`` selects nothing and makes no request.

    ``on_sec_down``: ``"raise"`` (default) propagates the error of a filing when the SEC is
    down (:func:`~company_corpus.live.sec.is_sec_down`), the original exception with the
    filing's accession as ``exc.accession``; ``"blind"`` counts it ``positions:fetch_failed``
    and leaves the filing without positions, as ``issuer_tables`` does. A filing whose files
    are gone (``SecNotFound``, HTTP 410) or malformed is blind in both modes. ``SecRefused`` and
    ``SecContactMissing`` always propagate. ``max_schemas`` is ``filing_positions``' bound."""
    if on_sec_down not in ("raise", "blind"):
        raise ValueError(f"on_sec_down must be 'raise' or 'blind', not {on_sec_down!r}")
    if accessions is not None and (period_from is not None or period_to is not None):
        raise ValueError("pass accessions or a report-date period, not both")
    mod = contracts_api(needed_by="live mode", extra="live")
    counters: Counter = Counter()
    selected: list[str] = []
    blind: dict[str, str] = {}
    rows = _positions(archive, sec, forms=forms, period_from=period_from, period_to=period_to,
                      counters=counters, accessions=accessions, on_sec_down=on_sec_down,
                      max_schemas=max_schemas, selected=selected, blind=blind) if forms else []
    placed = statement_rows(archive.cik, rows, acceptance=acceptance_times(archive),
                            manifest_doc_ids=set(), config=config, now=now)
    counters.update(placed.counters)
    return StatementPositions(table=contract_table(mod, mod.FILING_STATEMENTS, placed.rows),
                              counters=counters, selected=selected, blind=blind)


def issuer_tables(cik: str, sec: SecGet, *, config: Config, now: datetime,
                  positions_from: date | None, positions_to: date | None,
                  facts_max_age_s: float | None, submissions_max_age_s: float | None,
                  positions_forms: Collection[str] = POSITIONS_FORMS) -> IssuerTables:
    """Fetch companyfacts, submissions and the window's statement positions of ``cik`` and build
    its ``entity_observations``, ``fundamentals``, ``filings`` and ``filing_statements`` tables.
    A companyfacts 404 raises ``SecNotFound`` (the issuer has no XBRL facts)."""
    mod = contracts_api(needed_by="live mode", extra="live")
    cik = normalize_cik(cik)
    facts = json.loads(sec.get_bytes(COMPANYFACTS_URL.format(cik=cik), max_age_s=facts_max_age_s))
    archive = fetch_submissions(cik, sec, max_age_s=submissions_max_age_s, now=now)
    counters: Counter = Counter()
    statements = _positions(archive, sec, forms=positions_forms, period_from=positions_from,
                            period_to=positions_to, counters=counters)
    rows = issuer_rows(cik, archive, facts, statements, manifest_doc_ids=set(), config=config,
                       now=now, with_sic=has_column(mod.ENTITY_OBSERVATIONS, "sic"))
    counters.update(rows.counters)
    newest = list_filings(archive, forms=None, period_from=None, period_to=None)
    t = {contract.table_name: contract_table(mod, contract, contract_rows)
         for contract, contract_rows in rows.by_contract(mod)}
    return IssuerTables(
        cik=cik,
        entity_observations=t[mod.ENTITY_OBSERVATIONS.table_name],
        fundamentals=t[mod.FUNDAMENTALS.table_name],
        filings=t[mod.FILINGS.table_name],
        filing_statements=t[mod.FILING_STATEMENTS.table_name],
        latest_filing=newest[0] if newest else None,
        counters=counters)
