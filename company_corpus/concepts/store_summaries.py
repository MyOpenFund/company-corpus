"""Store rows -> period summaries with ratios: the store readers' entry point (the MCP calls it).

Input: the rows :func:`~company_corpus.concepts.selection.run_selection` returns for ONE issuer
(open-data-store ``fundamentals`` vintages and ``filing_statements`` as the Recipe reads them).
Output: :class:`~company_corpus.financials.PeriodSummary` objects whose ``values`` are F1's and
whose ``derived`` (point-in-time) and ``ttm`` ratios come from the same functions as F1, so a
store reader never computes a concept or a ratio itself.

The store carries the 9-month YTD band (``ytd9``, fundamentals 3.1.0), so the TTM Q4 rule defaults
to F1's ``q4_rule="ytd9"`` (Q4 = annual - 9-month YTD); ``"sum_of_quarters"`` (Q4 = annual - Q1 - Q2
- Q3, spec MCP-2 Q6) stays a parameter.

Publication date: pass the issuer's ``fundamentals`` rows as ``vintages`` (see
:func:`summaries_from_rows`). ``known_at`` is a UTC instant (open-data-store declares it
``timestamp("us", tz="UTC")``, so store rows arrive tz-aware; a reader may hand it back in its
session zone), read as a calendar date in ``publication_tz`` (default ``"America/New_York"``,
EDGAR's zone and the store's own ``store_known_at_fallback_tz``): a filing without an acceptance
time gets 23:59:59 New York, which is already the next day in UTC. On real store rows, which
carry EDGAR acceptance times (unlike the fixtures, built with no acceptance map), EDGAR gives a
filing accepted after 17:30 ET the next business day's ``filingDate``: for such late-accepted
filings ``publication_date`` can precede F1's (which uses ``filingDate``) by 1-3 days, and the
``>= period end`` filter can differ at that boundary. The same boundary reaches values, not
only the date: the selection's ``filed_before_period_end`` rule reads the store's acceptance
instant (F1: the ``filingDate``), so a filing accepted after 17:30 ET in the business days just
before a period end can be early in the store yet on time in F1 (never the reverse: the
``filingDate`` is never before the acceptance date); near a period end a ``drop`` concept's value,
not only the publication date, can then differ between F1 and the store. When the producer caps ``known_at`` at its
run time (``now``), the New York date can also fall before the filing date.

Currency (TASK-62, dictionary 3.0.0): the selection holds one row per unit. As in F1 (the same
functions in :mod:`~company_corpus.concepts.currency`), each period is in its first-published
currency (first filing carrying its flows, by ``known_at``; without ``vintages`` the selected rows
decide), values only filed in another currency are listed in ``currency_dropped``, and a period
first published in another currency than the issuer's latest one carries the filer's restated
figures in ``restated``. TTM and averages run one currency at a time.

One known difference from F1 that no fixture exercises: the first filing is picked by
``(known_at, filing_ref)`` where F1 takes point order, so two filings the same day (a 10-K and its
10-K/A) can give another accession with the same date (publication-date candidates are not
filtered by currency on either path).
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from ..financials import (
    _CURRENCY_RE,
    DERIVED,
    DERIVED_TTM,
    PeriodSummary,
    Q4Rule,
)
from .dictionary import Dictionary, load_dictionary
from .selection import DEFAULT_FILING_TZ
from .currency import Evidence, hiding_rows, period_currencies, row_currency, split_by_currency
from .summaries import (
    _derived_inputs,
    _F1_LABEL,
    _value,
    _dated,
    attach_ttm_per_currency,
    group_periods,
    with_quarters,
)

__all__ = ["DEFAULT_PUBLICATION_TZ", "concept_catalog", "group_periods", "metric_catalog",
           "summaries_from_rows"]

#: EDGAR's zone: a filing's date is its acceptance instant read there. The same zone as the
#: selection's ``DEFAULT_FILING_TZ`` (one zone, two names).
DEFAULT_PUBLICATION_TZ = DEFAULT_FILING_TZ


def summaries_from_rows(rows: Iterable[dict], *, company: str, company_current: str | None = None,
                        sic: str | None = None, sector_known: bool = True,
                        q4_rule: Q4Rule = "ytd9",
                        vintages: Iterable[dict] | None = None,
                        publication_tz: str = DEFAULT_PUBLICATION_TZ,
                        dictionary: Dictionary | None = None) -> list[PeriodSummary]:
    """One summary per allowed duration period of one issuer's selection ``rows``, newest first.

    ``vintages`` are the issuer's ``fundamentals`` rows the selection ran on. The publication
    date is, as in F1, the earliest filing of the period's dictionary-tag duration vintages (and
    derived values) made once the period had ended (its ``known_at`` read as a date in
    ``publication_tz``), the accession that filing's; its instant vintages date it only when no
    duration one was filed once it had ended. Without ``vintages`` only the selected rows are at
    hand, the latest vintage per tag and period, instants included: the date is then the first
    filing of a selected row, which can be later than the real first publication (a later filing
    re-reported every row) or earlier (selected balances from an interim report's comparative:
    jbs FY2024 is dated by the 2025-11-13 6-K, not the 2026-03-25 20-F). A period with no such
    filing (only seen before it ended) has no summary, as in F1. ``sector_known=False`` (no SIC
    in the store) leaves every ``sector_relevant`` None.
    """
    d = dictionary or load_dictionary()
    zone = ZoneInfo(publication_tz)
    selected = list(rows)
    rows = with_quarters(selected, d)

    def utc(at: datetime) -> datetime:  # a naive known_at is UTC, as the store writes it
        return at if at.tzinfo else at.replace(tzinfo=timezone.utc)

    def day(at: datetime) -> date:
        return utc(at).astimezone(zone).date()

    namespaces = sorted({s.ns for s in d.tag_specs().values()})
    filed_at: dict[tuple[date, str], list[dict]] = {}
    if vintages is not None:
        chain_tags = {full for t in d.tables for e in t.entries.values() for full in e.all_tags}
        # Selection rows always carry their entity keys (synthetic ones may not); vintages may be
        # arbitrary dicts, so they are read with .get and kept only for the rows' issuer.
        issuers = {(r["entity_scheme"], r["entity_value"]) for r in rows if "entity_value" in r}
        for v in vintages:
            if v["original_tag"] in chain_tags and (
                    not issuers or (v.get("entity_scheme"), v.get("entity_value")) in issuers):
                filed_at.setdefault((v["valid_date"], v["frequency"]), []).append(v)
        if any(r["frequency"] != "instant" for r in rows) and not filed_at:
            raise ValueError("vintages hold no row of this issuer's selected tags: pass the "
                             "fundamentals rows the selection ran on")
    evidence: dict[tuple[date, str], list[Evidence]] = {}
    for key, vs in filed_at.items():
        for v in vs:
            cur = row_currency(v.get("unit"))
            if cur is not None and day(v["known_at"]) >= v["valid_date"]:
                evidence.setdefault(key, []).append(
                    Evidence((utc(v["known_at"]), v["filing_ref"]), v["filing_ref"], cur))
    currencies = period_currencies(
        sorted({(r["valid_date"], r["frequency"]) for r in rows if r["frequency"] != "instant"}),
        evidence, rows)
    split = split_by_currency(rows, currencies, dated=_dated(currencies, evidence))

    def summaries_of(series: list[dict], *, restated: bool) -> dict[tuple[date, str], PeriodSummary]:
        duration, _, allowed = group_periods(
            series, hiding=None if restated else hiding_rows(series, split.currencies))

        def first_filing(r: dict, end: date) -> dict:
            """A derived row's candidate: the later of its inputs' first filings among the
            vintages (an input without vintages: its selected row). Inputs match its unit and are
            looked up in every row: an input whose period is in another series still dates it."""
            candidates = []
            for tag, input_end, input_freq, fallback in _derived_inputs(r, rows):
                firsts = [v for v in filed_at.get((input_end, input_freq), ())
                          if v["original_tag"] == tag and day(v["known_at"]) >= input_end
                          and v.get("unit") == r["unit"]]
                candidates.append(min(firsts, key=lambda v: (utc(v["known_at"]), v["filing_ref"]))
                                  if firsts else fallback)
            return max(candidates, key=lambda v: utc(v["known_at"]))  # the later input wins a tie

        out: dict[tuple[date, str], PeriodSummary] = {}
        for (end, freq), per_concept in duration.items():
            # a restated block joins a published summary: the published series decides which
            # periods have one (a restated quarter alone never makes an issuer file quarters)
            if freq not in allowed and not restated:
                continue
            currency = split.latest if restated else split.currency_of(end, freq)
            # a period's balances in its own currency (another period ending that day can be in
            # another one), plus the share counts
            merged = {**per_concept, **split.instants_in(end, currency)}
            values = {k: _value(merged[k], d, namespaces) for k in d.concepts if k in merged}
            if restated and not any(row_currency(v["unit"]) == currency for v in values.values()):
                continue  # the filer never restated this period's money

            # As in F1: a restated block is dated by its first filing in the restated currency,
            # the published series by its first filing with money in its own currency; a value
            # with no currency (a share count) dates it only from such a filing, so a held-back
            # or unsettled filing never dates it. A period with no money: its values as they are.
            pool = ([*filed_at.get((end, freq), ()), *filed_at.get((end, "instant"), ())]
                    if vintages is not None else list(merged.values()))
            own = {v["filing_ref"] for v in pool
                   if day(v["known_at"]) >= end and row_currency(v.get("unit")) == currency}

            def mine(v: dict, _cur=currency, _own=own) -> bool:
                c = row_currency(v.get("unit"))
                if _cur is None:
                    return not restated or c is None  # no money anywhere: as before
                if restated or c is not None:
                    return c == _cur
                return not _own or v["filing_ref"] in _own

            # A derived quarter (chantier 12) is a candidate too, dated by the later of its
            # inputs' first filings (their selected rows without vintages), so a derived Q4 is
            # dated by the 10-K, or by a 9M first published after it (a new filer's comparative).
            # A period whose duration values are all derived is dated by those candidates only.
            derived = [first_filing(r, end) for r in per_concept.values() if r.get("derived")]
            if len(derived) == len(per_concept):
                candidates = derived
            elif vintages is not None:
                # As in F1: the flows date the period, its balances only when no flow was filed
                # once it had ended.
                candidates = [*(v for v in filed_at.get((end, freq), ()) if mine(v)), *derived]
                if not any(day(r["known_at"]) >= end for r in candidates):
                    candidates = [v for v in filed_at.get((end, "instant"), []) if mine(v)]
            else:
                candidates = [r for r in merged.values() if mine(r)]
            reported = [r for r in candidates if day(r["known_at"]) >= end]
            if not reported:
                continue
            first = min(reported, key=lambda r: (utc(r["known_at"]), r["filing_ref"]))
            out[(end, freq)] = PeriodSummary(
                period_end=end, frequency=_F1_LABEL.get(freq, freq),
                publication_date=day(first["known_at"]), sec_form="XBRL",
                accession=first["filing_ref"], company=company,
                company_current=company_current or company, values=values,
                currency=currency or next((v["unit"] for v in values.values()
                                           if _CURRENCY_RE.match(v["unit"])), "USD"),
                sic=sic, sector_known=sector_known, debt_rule="concepts",
                currency_dropped=() if restated else split.dropped.get((end, freq), ()))
        return out

    published = summaries_of(split.published, restated=False)
    if split.restated:
        restated = summaries_of(split.restated, restated=True)
        for key, s in published.items():
            if s.currency != split.latest:
                s.restated = restated.get(key)
    out = sorted(published.values(), key=lambda s: (s.period_end or date.min, s.frequency),
                 reverse=True)
    attach_ttm_per_currency(selected, out, dictionary=d, q4_rule=q4_rule,
                            currencies=split.currencies, tz=publication_tz)
    return out


def concept_catalog(dictionary: Dictionary | None = None) -> list[dict]:
    """The dictionary's concepts: ``key``, ``label``, ``kind``, ``statement``, ``instant``.

    ``kind`` is ``money``, ``money/shares`` or ``shares``: a concept has no fixed unit since the
    dictionary spans taxonomies and reporting currencies (a value's unit is on its summary)."""
    d = dictionary or load_dictionary()
    return [{"key": c.key, "label": c.label, "kind": c.kind, "statement": c.statement,
             "instant": c.instant} for c in d.concepts.values()]


def metric_catalog() -> list[dict]:
    """The computed metrics: point-in-time (``DERIVED``) then trailing-twelve-month."""
    return [{"key": m.key, "label": m.label, "unit": m.unit, "ttm": ttm,
             "annual_only": m.annual_only}
            for ttm, metrics in ((False, DERIVED), (True, DERIVED_TTM)) for m in metrics]
