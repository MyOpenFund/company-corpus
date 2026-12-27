"""SEC companyfacts -> F1 period summaries, through the selection the store's readers use (spec §8)."""
from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal

import pyarrow as pa

from ..config import DEFAULT_CURRENCY_ANCHOR_TAGS
from ..financials import (
    FlowSeries,
    PeriodSummary,
    Q4Rule,
    _attach_ttm,
    _TTM_FLOW_KEYS,
    reporting_currency,
)
from ..opendata.fundamentals import (
    Point,
    _quantized,
    as_filed_points,
    flatten_with_namespace,
    ingest_namespaces,
)
from .coverage import coverage, positioned_tags
from .currency import (CurrencySplit, Evidence, currency_view, hiding_rows, period_currencies,
                       row_currency, split_by_currency)
from .dictionary import Dictionary, load_dictionary
from .selection import DEFAULT_FILING_TZ, run_selection

#: The F1 engine's own bands, in days = end - start + 1 (its historical 80-100, 160-200, 250-290
#: and 330-400 on end - start). Wider than the store's: a 10-KT transition stays an annual summary.
F1_DURATION_BANDS: tuple[tuple[str, int, int], ...] = (
    ("quarterly", 81, 101),
    ("semiannual", 161, 201),
    ("ytd9", 251, 291),
    ("annual", 331, 401),
)
F1_FREQUENCIES = ("quarterly", "semiannual", "ytd9", "annual")
#: F1 says "semi-annual" in its rows and doc ids.
_F1_LABEL = {"semiannual": "semi-annual"}
#: F1 has no acceptance time at hand: filings order by filing date, at the end of that day.
_END_OF_DAY = time(23, 59, 59)

FACT_SCHEMA = pa.schema([
    ("entity_scheme", pa.string()), ("entity_value", pa.string()), ("original_tag", pa.string()),
    ("period_start", pa.date32()), ("frequency", pa.string()), ("basis", pa.string()),
    ("value", pa.decimal128(38, 6)), ("unit", pa.string()), ("filing_ref", pa.string()),
    ("source_doc_id", pa.string()), ("known_at", pa.timestamp("us", tz="UTC")),
    ("valid_date", pa.date32()), ("source_code", pa.string())])
POSITION_SCHEMA = pa.schema([
    ("entity_scheme", pa.string()), ("entity_value", pa.string()), ("filing_ref", pa.string()),
    ("statement", pa.string()), ("tag", pa.string()), ("tag_version", pa.string()),
    ("known_at", pa.timestamp("us", tz="UTC"))])


@dataclass
class Selected:
    rows: list[dict]
    points: list[Point]
    counters: Counter = field(default_factory=Counter)


def _end_of_day(day: date) -> datetime:
    return datetime.combine(day, _END_OF_DAY, tzinfo=timezone.utc)


def _filed(raw: str) -> date | None:
    """``YYYYMMDD`` as in the bulk files."""
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except (TypeError, ValueError):
        return None


def facts_table(points: list[Point]) -> pa.Table:
    return pa.Table.from_pylist([
        {"entity_scheme": "cik", "entity_value": "f1", "original_tag": f"{p.ns}:{p.tag}",
         "period_start": p.start, "frequency": p.frequency, "basis": "consolidated",
         "value": _quantized(p.value), "unit": p.unit, "filing_ref": p.accn, "source_doc_id": None,
         "known_at": _end_of_day(p.filed), "valid_date": p.end, "source_code": "sec"}
        for p in points], schema=FACT_SCHEMA)


def positions_table(statements: Sequence[dict]) -> pa.Table:
    rows = []
    for s in statements:
        day = _filed(s.get("filed"))
        if day is not None:
            rows.append({"entity_scheme": "cik", "entity_value": "f1", "filing_ref": s["accn"],
                         "statement": s["statement"], "tag": s["tag"],
                         "tag_version": s.get("version") or "", "known_at": _end_of_day(day)})
    return pa.Table.from_pylist(rows, schema=POSITION_SCHEMA)


def select_for_f1(facts: dict, statements: Sequence[dict] = (),
                  dictionary: Dictionary | None = None) -> Selected:
    """Selection over one issuer's companyfacts and statement positions, in the F1 bands. Each
    filing's money is in its own currency (the per-filing rule of ``as_filed_points``); the
    selection keeps one row per unit, and :mod:`~company_corpus.concepts.currency` decides which
    series a row belongs to (TASK-62: no issuer-wide currency filter any more)."""
    d = dictionary or load_dictionary()
    flat = flatten_with_namespace(facts, ingest_namespaces(d))
    counters = Counter()
    points = [p for p in as_filed_points(flat, F1_DURATION_BANDS, counters,
                                         DEFAULT_CURRENCY_ANCHOR_TAGS, dictionary=d,
                                         frequencies=F1_FREQUENCIES)
              if p.filed is not None and _quantized(p.value) is not None]
    return Selected(run_selection(facts_table(points), positions_table(statements), d), points,
                    counters)


def _plain(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def _value(row: dict, d: Dictionary, namespaces: Sequence[str]) -> dict:
    """One summary value. A derived quarter (chantier 12) reports its later input's filed tag,
    without the ``derived:`` prefix (the formula is in ``derived``): the engine compares tags by
    equality (e.g. the mixed equity base gate of ``compute_derived``). ``broad_definition``
    (TASK-63): the value comes from a line broader than the concept (a row without the key, as
    written before dictionary 3.1.0, reads False)."""
    tag = row["original_tag"].removeprefix("derived:")
    for ns in namespaces:
        tag = tag.replace(f"{ns}:", "")
    return {"value": _plain(row["value"]), "unit": row["unit"],
            "label": d.concepts[row["concept"]].label, "tag": tag, "location": row["location"],
            "conflict": row["conflict"], "on_statement": row["on_statement"],
            "broad_definition": bool(row.get("broad_definition")),
            "derived": derived_formula(row)}


def group_periods(rows: Iterable[dict], *, hiding: Iterable[dict] | None = None
                  ) -> tuple[dict[tuple[date, str], dict[str, dict]],
                             dict[date, dict[str, dict]], set[str]]:
    """Selection rows grouped by period: duration rows by ``(valid_date, frequency)`` (ytd9
    excluded), instant rows by date, and the duration frequencies that get a summary.

    ``rows`` are one issuer's rows with their derived quarters (:func:`with_quarters`). Annual
    and semiannual periods always get one, semiannual decided per period (spec 13 R2): a 6-month
    end hidden by :func:`~company_corpus.concepts.quarters.hidden_semiannual` (redundant with a
    quarter) is left out of ``duration``, every other one is kept, whatever the issuer does in
    other years, so the older semiannual years of a later quarterly filer get summaries.
    ``hiding``: the rows that may hide a 6-month end, when not ``rows`` (TASK-62:
    :func:`~company_corpus.concepts.currency.hiding_rows`).
    Quarterly periods get one when the issuer has at least one FILED quarter: a derived quarter
    alone (a semi-annual reporter with a 9-month YTD) gives no quarterly summary (spec 12 rules
    6, 10). Shared by :func:`build_summaries` and the store readers'
    :func:`~company_corpus.concepts.store_summaries.summaries_from_rows`."""
    from .quarters import hidden_semiannual  # quarters imports this module's bands

    rows = list(rows)
    hidden = hidden_semiannual(rows if hiding is None else list(hiding))
    duration: dict[tuple[date, str], dict[str, dict]] = {}
    instant: dict[date, dict[str, dict]] = {}
    for r in rows:
        if r["frequency"] == "instant":
            instant.setdefault(r["valid_date"], {})[r["concept"]] = r
        elif r["frequency"] == "semiannual" and r["valid_date"] in hidden:
            continue
        elif r["frequency"] != "ytd9":
            duration.setdefault((r["valid_date"], r["frequency"]), {})[r["concept"]] = r
    # Filed rows only: a derived quarter never makes an issuer "file quarters" (rules 6, 10).
    files_quarters = any(r["frequency"] == "quarterly" and derived_formula(r) is None
                         for r in rows)
    allowed = {"annual", "semiannual"} | ({"quarterly"} if files_quarters else set())
    return duration, instant, allowed


#: The ``derived`` marker of a derived row whose formula is unknown: its ``derived`` key was
#: dropped (a projection) and its later input is not among the rows. Never a filed value.
DERIVED_UNKNOWN = "derived"
_DERIVED_TAG_PREFIX = "derived:"


def derived_formula(row: dict) -> str | None:
    """The row's ``derived`` formula; :data:`DERIVED_UNKNOWN` for a derived quarter that lost its
    ``derived`` key (``original_tag`` ``derived:...``, the guard of ``with_derived_quarters``);
    None for a filed row."""
    formula = row.get("derived")
    if formula is not None:
        return formula
    return DERIVED_UNKNOWN if str(row.get("original_tag") or "").startswith(_DERIVED_TAG_PREFIX) \
        else None


_INPUT_KEYS = ("concept", "entity_scheme", "entity_value", "basis", "source_code", "unit")


def _derived_inputs(row: dict, rows: Sequence[dict]) -> list[tuple[str, date, str, dict]]:
    """A derived quarter's inputs among ``rows`` (its selection), later input first, each as
    ``(original_tag, valid_date, frequency, row)``: what both summary paths look up to find the
    inputs' FIRST filings (a derived value is public once both inputs are: at the later of
    those first filings). The later input is the row the derived one copied (same tag,
    ``valid_date``); the earlier one ends the day before the quarter starts and shares the later
    one's fiscal-year start. A missing later input gives the derived row itself in its place; a
    missing earlier input is left out."""
    from .quarters import PAIRS

    pair = next(((e, lt) for e, lt, f in PAIRS if f == row.get("derived")), None)
    tag = str(row.get("original_tag") or "").removeprefix(_DERIVED_TAG_PREFIX)
    if pair is None:
        return [(tag, row["valid_date"], "", row)]
    earlier_f, later_f = pair

    def same(x: dict) -> bool:
        return derived_formula(x) is None and all(x.get(k) == row.get(k) for k in _INPUT_KEYS)

    later = next((x for x in rows if x["frequency"] == later_f and x["valid_date"] == row[
        "valid_date"] and x.get("original_tag") == tag and same(x)), None)
    out = [(tag, row["valid_date"], later_f, later or row)]
    if later is not None and row.get("period_start") is not None:
        end = row["period_start"] - timedelta(days=1)
        earlier = next((x for x in rows if x["frequency"] == earlier_f and x["valid_date"] == end
                        and x.get("period_start") == later.get("period_start") and same(x)),
                       None)
        if earlier is not None:
            out.append((earlier["original_tag"], end, earlier_f, earlier))
    return out


def _restore_formulas(rows: list[dict]) -> list[dict]:
    """Derived quarters without a ``derived`` key get their formula back from their later input
    (same concept, entity, basis, source, unit and end; ``original_tag`` the derived one without
    its prefix), else :data:`DERIVED_UNKNOWN`. Other rows are returned as they are."""
    from .quarters import PAIRS

    by_freq = {later: f for _, later, f in PAIRS}

    def same(a: dict, b: dict) -> bool:
        return all(a.get(k) == b.get(k) for k in ("concept", "entity_scheme", "entity_value",
                                                  "basis", "source_code", "unit", "valid_date"))

    out = []
    for r in rows:
        if r.get("derived") is None and derived_formula(r) is not None:
            tag = r["original_tag"].removeprefix(_DERIVED_TAG_PREFIX)
            later = next((x for x in rows if x["frequency"] in by_freq
                          and x.get("original_tag") == tag and same(x, r)), None)
            r = {**r, "derived": by_freq[later["frequency"]] if later else DERIVED_UNKNOWN}
        out.append(r)
    return out


def with_quarters(rows: Iterable[dict], dictionary: Dictionary | None = None) -> list[dict]:
    """Selection rows plus their derived quarters (chantier 12), as both summary paths group
    them: :func:`build_summaries` here and the store readers'
    :func:`~company_corpus.concepts.store_summaries.summaries_from_rows`. Every derived row
    carries its ``derived`` formula (restored when a projection dropped the key)."""
    from .quarters import with_derived_quarters  # quarters imports this module's bands

    return _restore_formulas(with_derived_quarters(rows, dictionary))


def ttm_rows(rows: Iterable[dict]) -> list[dict]:
    """The rows TTM reads: every row but the derived Q4s (spec rule 7). The Q4 rule (``ytd9`` or
    ``sum_of_quarters``) keeps deciding the fiscal year-end quarter; derived Q2/Q3 are ordinary
    quarters to it. A derived row is recognised by its ``derived`` key or, when that was
    dropped, by its ``derived:`` tag; one whose formula cannot be restored is left out too
    (it could be a Q4)."""
    from .quarters import FORMULA_Q4

    return [r for r in _restore_formulas(list(rows))
            if r.get("derived") not in (FORMULA_Q4, DERIVED_UNKNOWN)]


def filed_ttm_rows(rows: Iterable[dict]) -> list[dict]:
    """:func:`ttm_rows` without the derived quarters: the flows whose TTM decides which TTM
    metrics rest on derived Q2/Q3 (spec 13 R3)."""
    return [r for r in ttm_rows(rows) if derived_formula(r) is None]


def _flow_series(rows: Iterable[dict]) -> FlowSeries:
    """The TTM flow concepts of selection rows, by band (quarterly, annual, ytd9) and period end."""
    buckets: dict[str, dict[str, dict[date, float]]] = {"quarterly": {}, "annual": {}, "ytd9": {}}
    starts: dict[str, dict[str, dict[date, date | None]]] = {"annual": {}, "ytd9": {}}
    for r in rows:
        if r["concept"] in _TTM_FLOW_KEYS and r["frequency"] in buckets:
            buckets[r["frequency"]].setdefault(r["concept"], {})[r["valid_date"]] = _plain(r["value"])
            if r["frequency"] in starts:
                starts[r["frequency"]].setdefault(r["concept"], {})[r["valid_date"]] = (
                    r.get("period_start"))
    return FlowSeries(**buckets, annual_start=starts["annual"], ytd9_start=starts["ytd9"])


def _ambiguous_flows(rows: Sequence[dict],
                     d: Dictionary) -> dict[tuple[str, date], tuple[float, ...]]:
    """Each ambiguous quarter of the selection ``rows`` (spec 14 §5.2) as ``(concept,
    valid_date)`` -> its candidate values in D4 order: what TTM blocks and tries (spec 14 §5.3).
    Shared by both summary paths. Keys of two entities or units on one date (not seen on one
    issuer) pool their candidates."""
    from .quarters import _ambiguities  # quarters imports this module's bands

    out: dict[tuple[str, date], tuple[float, ...]] = {}
    for rec, candidates, _ in _ambiguities(list(rows), d):
        key = (rec["concept"], rec["valid_date"])
        out[key] = out.get(key, ()) + tuple(float(c["value"]) for c in candidates)
    return out


def f1_evidence(points: Iterable[Point], chain_tags: Collection[str]
                ) -> dict[tuple[date, str], list[Evidence]]:
    """The money each filing reported for each period once it had ended (F1 points of the
    dictionary chains), by ``(end, frequency)`` and ``(end, "instant")``: what decides a period's
    published currency (:func:`~company_corpus.concepts.currency.period_currencies`). Ordered as
    F1 dates a period: by filing date, then point order."""
    out: dict[tuple[date, str], list[Evidence]] = {}
    for n, p in enumerate(points):
        cur = row_currency(p.unit)
        if cur is None or f"{p.ns}:{p.tag}" not in chain_tags or p.filed < p.end:
            continue
        out.setdefault((p.end, p.frequency), []).append(Evidence((p.filed, n), p.accn, cur))
    return out


def _duration_keys(rows: Iterable[dict]) -> list[tuple[date, str]]:
    return sorted({(r["valid_date"], r["frequency"]) for r in rows if r["frequency"] != "instant"})


def f1_split(selected: Selected, rows: Sequence[dict], d: Dictionary) -> CurrencySplit:
    """The F1 path's split of ``rows`` (the selection with its derived quarters)."""
    chain_tags = {full for t in d.tables for e in t.entries.values() for full in e.all_tags}
    evidence = f1_evidence(selected.points, chain_tags)
    currencies = period_currencies(_duration_keys(rows), evidence, rows)
    return split_by_currency(rows, currencies, dated=_dated(currencies, evidence))


def _dated(currencies, evidence) -> set[tuple[date, str]]:
    """The periods a filing dates: money evidence for their flows or for their end's balances."""
    return {k for k in currencies if evidence.get(k) or evidence.get((k[0], "instant"))}


def build_summaries(facts: dict, *, company: str, company_current: str, name_for_date=None,
                    since_year: int | None = None, until_year: int | None = None,
                    sic: str | None = None, statements: Sequence[dict] = (),
                    dictionary: Dictionary | None = None) -> list[PeriodSummary]:
    """One summary per reporting period as the company reports it: annual, quarterly when the
    issuer files quarters, and semi-annual for every half-year no quarter makes redundant (see
    :func:`group_periods`). The publication date is the earliest filing of
    the period's flows (its duration facts) made once the period had ended: a filing can already
    hold a fact about a later period, such as a declared dividend. Its balances (instants) date it
    only when no flow was filed once it had ended: an interim report repeating the last year-end
    balance sheet as a comparative must not date that year before its annual report. A period
    only seen before it ended has no summary.
    The values are the selection's, plus the derived quarters (chantier 12): a derived value is
    a publication-date candidate of its period too, dated by the later of its two inputs' first
    filings (usually the 6M, 9M or FY point), so a derived Q4 gets a quarterly summary dated and
    accessioned by the 10-K. When every duration value of a period is derived, only those
    candidates date it.

    Currency (TASK-62): each period's values are in its first-published currency
    (:mod:`~company_corpus.concepts.currency`); a value only filed in another currency is left
    out and listed in ``currency_dropped``. A period first published in another currency than
    the issuer's latest one carries the filer's restated figures in ``restated``."""
    d = dictionary or load_dictionary()
    selected = select_for_f1(facts, statements, d)
    specs = d.tag_specs()
    namespaces = sorted({s.ns for s in specs.values()})
    chain_tags = {full for t in d.tables for e in t.entries.values() for full in e.all_tags}
    all_rows = with_quarters(selected.rows, d)
    split = f1_split(selected, all_rows, d)
    points_at: dict[tuple[date, str], list[Point]] = {}
    for p in selected.points:
        if f"{p.ns}:{p.tag}" in chain_tags:
            points_at.setdefault((p.end, p.frequency), []).append(p)
    fallback_currency = _currency(facts, d)

    def summaries_of(rows: list[dict], *, restated: bool) -> dict[tuple[date, str], PeriodSummary]:
        duration, _, allowed = group_periods(
            rows, hiding=None if restated else hiding_rows(rows, split.currencies))

        def first_filing(r: dict, end: date) -> tuple[date, str, str | None]:
            """A derived value's candidate: the later of its inputs' first filings (an input not
            among the points: its selected row's filing). Inputs match the row's unit and are
            looked up in every row: an input whose own period was published in another currency
            still dates the quarter (no look-ahead)."""
            candidates = []
            for tag, input_end, input_freq, fallback in _derived_inputs(r, all_rows):
                firsts = [p for p in points_at.get((input_end, input_freq), ())
                          if f"{p.ns}:{p.tag}" == tag and p.filed >= input_end
                          and p.unit == r["unit"]]
                if firsts:
                    p = min(firsts, key=lambda p: p.filed)
                    candidates.append((p.filed, p.accn, p.form))
                else:
                    form = next((p.form for ps in points_at.values() for p in ps
                                 if p.accn == fallback["filing_ref"]), None)
                    candidates.append((fallback["known_at"].date(), fallback["filing_ref"], form))
            return max(candidates, key=lambda c: c[0])  # the later input first: it wins a tie

        out: dict[tuple[date, str], PeriodSummary] = {}
        for (end, freq), per_concept in duration.items():
            # a restated block joins a published summary: the published series decides which
            # periods have one (a restated quarter alone never makes an issuer file quarters)
            if freq not in allowed and not restated:
                continue
            if since_year is not None and end.year < since_year:
                continue
            if until_year is not None and end.year > until_year:
                continue
            currency = (split.latest if restated else split.currency_of(end, freq)) \
                or fallback_currency
            # a period's balances in its own currency (another period ending that day can be in
            # another one), plus the share counts
            merged = {**per_concept, **split.instants_in(end, currency)}
            values = {key: _value(merged[key], d, namespaces) for key in d.concepts if key in merged}
            if restated and not any(row_currency(v["unit"]) == currency for v in values.values()):
                continue  # the filer never restated this period's money

            # A period is dated by the first filing of what it shows: a restated block by its
            # first filing in the restated currency, the published series by its first filing
            # with money in its own currency. A point with no currency (a share count) dates it
            # only from such a filing: a filing the guard held back, or whose currency did not
            # settle, never dates the period another filing fills (that would date values first
            # filed a year later by the earlier report: review 2026-12-23). Money filed before the
            # period ended dates nothing, so it does not count either. A period with no money at
            # all is dated by its points as they are.
            own = {p.accn for k in ((end, freq), (end, "instant"))
                   for p in points_at.get(k, ())
                   if p.filed >= end and row_currency(p.unit) == currency}

            def mine(p: Point, _cur=currency, _own=own) -> bool:
                c = row_currency(p.unit)
                if _cur is None:
                    return not restated or c is None  # no money anywhere: as before
                if restated or c is not None:
                    return c == _cur
                return not _own or p.accn in _own

            # Filed points first: on a tie the earliest filed point wins, as before chantier 12.
            derived = [first_filing(r, end) for r in per_concept.values() if r.get("derived")]
            all_derived = len(derived) == len(per_concept)
            flows = [] if all_derived else [(p.filed, p.accn, p.form)
                                            for p in points_at.get((end, freq), ()) if mine(p)]
            reported = [c for c in (*flows, *derived) if c[0] >= end]
            if not reported and not all_derived:  # no flow filed once it had ended: balances
                reported = [(p.filed, p.accn, p.form) for p in points_at.get((end, "instant"), ())
                            if p.filed >= end and mine(p)]
            if not reported:
                continue
            filed, accn, form = min(reported, key=lambda c: c[0])
            pit = name_for_date(filed) if name_for_date else company
            out[(end, freq)] = PeriodSummary(
                period_end=end, frequency=_F1_LABEL.get(freq, freq), publication_date=filed,
                sec_form=form or "XBRL", accession=accn, company=pit or company,
                company_current=company_current, values=values, currency=currency, sic=sic,
                debt_rule="concepts",
                currency_dropped=() if restated else split.dropped.get((end, freq), ()))
        return out

    published = summaries_of(split.published, restated=False)
    if split.restated:
        restated = summaries_of(split.restated, restated=True)
        for key, s in published.items():
            if s.currency != split.latest:
                s.restated = restated.get(key)
    summaries = sorted(published.values(), key=lambda s: (s.period_end or date.min, s.frequency),
                       reverse=True)
    return summaries


def _currency(facts: dict, d: Dictionary) -> str:
    return reporting_currency(flatten_with_namespace(facts, ingest_namespaces(d))) or "USD"


def _comparative(rows: Sequence[dict], s: PeriodSummary, d: Dictionary,
                 namespaces: Sequence[str]) -> PeriodSummary | None:
    """The filer's same-currency comparative of ``s``'s period among one currency's ``rows``: a
    summary used only as the prior year of an average (TASK-62 Q2), never published."""
    freq = {v: k for k, v in _F1_LABEL.items()}.get(s.frequency, s.frequency)
    merged = {r["concept"]: r for r in rows if r["valid_date"] == s.period_end
              and r["frequency"] in (freq, "instant")}
    if not any(row_currency(r["unit"]) for r in merged.values()):
        return None  # shares only: nothing to average
    values = {k: _value(merged[k], d, namespaces) for k in d.concepts if k in merged}
    return PeriodSummary(period_end=s.period_end, frequency=s.frequency, publication_date=None,
                         sec_form="", accession="", company=s.company,
                         company_current=s.company_current, values=values, sic=s.sic,
                         sector_known=s.sector_known, debt_rule=s.debt_rule)


#: How far back a TTM metric or an average of a summary can read (a 12-month window, the 300
#: days before it under ``sum_of_quarters``, a prior year up to 385 days): the summaries with a
#: period of another currency in that span read that currency's comparatives point in time.
_CROSSING_DAYS = 750


def _known_on(r: dict, zone: ZoneInfo) -> date:
    """The day a row was known, in ``zone`` (F1 and store rows alike)."""
    at = r["known_at"]
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return at.astimezone(zone).date()


def attach_ttm_per_currency(selected_rows: Sequence[dict], summaries: Sequence[PeriodSummary], *,
                            dictionary: Dictionary, q4_rule: Q4Rule = "ytd9",
                            currencies: Mapping[tuple[date, str], str] | None = None,
                            tz: str = DEFAULT_FILING_TZ) -> None:
    """TTM metrics on ``summaries`` and their ``restated`` blocks, one currency at a time
    (TASK-62): each series' TTM windows and averages read only rows in that series' currency, so
    no sum, difference or average mixes two currencies. One currency: exactly the TTM of every
    summary on all rows.

    Around a change (Q2): a summary whose window or prior year (``_CROSSING_DAYS``) holds a
    period published in another currency reads only the rows known on its own publication date
    (read in ``tz``), its own period's excepted: the comparatives its dating filing, or an
    earlier one, gave; without them, the metrics that need them stay empty. Its prior year then
    comes from those values. A known limit: a row is the latest vintage, so a comparative
    re-filed later with the same value is left out too (the metric is then empty, never wrong).

    ``selected_rows`` are the selection rows before derived quarters (both paths);
    ``currencies`` the issuer's published currency per period (``CurrencySplit.currencies``),
    which says which periods are in another currency (without it: the summaries' currencies)."""
    d = dictionary
    namespaces = sorted({s.ns for s in d.tag_specs().values()})
    targets: dict[str, list[PeriodSummary]] = {}
    for s in summaries:
        targets.setdefault(s.currency, []).append(s)
        if s.restated is not None:
            targets.setdefault(s.restated.currency, []).append(s.restated)
    with_q = with_quarters(selected_rows, d)
    zone = ZoneInfo(tz)
    for currency, mine in sorted(targets.items()):
        pre = currency_view(selected_rows, currency)
        rows = currency_view(with_q, currency)
        foreign = ({end for (end, _), c in currencies.items() if c != currency}
                   if currencies is not None else
                   {s.period_end for s in summaries if s.period_end and s.currency != currency})

        def run(ttm_on: list[PeriodSummary], rows_c: list[dict], pre_c: list[dict]) -> None:
            covered = {(x.frequency, x.period_end) for x in ttm_on}
            comparatives = [c for s in summaries if (s.frequency, s.period_end) not in covered
                            for c in [_comparative(rows_c, s, d, namespaces)] if c is not None]
            _attach_ttm(_flow_series(ttm_rows(rows_c)), [*ttm_on, *comparatives],
                        ttm_keys=_TTM_FLOW_KEYS, q4_rule=q4_rule,
                        filed_series=_flow_series(filed_ttm_rows(rows_c)),
                        ambiguous=_ambiguous_flows(pre_c, d),
                        narrow_series=_flow_series(r for r in ttm_rows(rows_c)
                                                   if not r.get("broad_definition")))

        crossing = [s for s in mine if s.period_end and s.publication_date and any(
            e != s.period_end and 0 < (s.period_end - e).days <= _CROSSING_DAYS for e in foreign)]
        ids = {id(s) for s in crossing}
        run([s for s in mine if id(s) not in ids], rows, pre)
        for s in crossing:
            def known(r: dict, _s=s) -> bool:
                return r["valid_date"] == _s.period_end or _known_on(r, zone) <= _s.publication_date
            known_pre = [r for r in selected_rows if known(r)]
            run([s], currency_view(with_quarters(known_pre, d), currency),
                currency_view(known_pre, currency))


def attach_ttm(facts: dict, summaries: list[PeriodSummary], *, statements: Sequence[dict] = (),
               dictionary: Dictionary | None = None, q4_rule: Q4Rule = "ytd9") -> None:
    """TTM metrics on F1 ``summaries``, from the selection plus its derived Q2/Q3 (spec rule 7:
    a quarterly TTM at Q2/Q3 of a year-to-date filer becomes computable). A TTM metric resting on
    them is marked in ``ttm_from_derived`` (spec 13 R3). A TTM metric that would rest on an
    ambiguous quarter has no value and is marked in ``ttm_ambiguous`` (spec 14 §5.3). One
    currency at a time (:func:`attach_ttm_per_currency`)."""
    d = dictionary or load_dictionary()
    selected = select_for_f1(facts, statements, d)
    split = f1_split(selected, with_quarters(selected.rows, d), d)
    attach_ttm_per_currency(selected.rows, summaries, dictionary=d, q4_rule=q4_rule,
                            currencies=split.currencies)


def f1_coverage(facts: dict, statements: Sequence[dict] = (),
                dictionary: Dictionary | None = None) -> Counter:
    d = dictionary or load_dictionary()
    on_statement = positioned_tags(((s["accn"], s["tag"], s.get("version") or "")
                                    for s in statements), d)
    return coverage(select_for_f1(facts, statements, d).rows, on_statement, d)
