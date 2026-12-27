"""Standalone quarters derived from year-to-date rows (chantier 12).

An issuer that files its statements year to date (3, 6, 9 months, then the fiscal year) has a
filed quarter for Q1 only. :func:`with_derived_quarters` adds the others to a selection, as
ordinary ``quarterly`` rows marked derived: Q2 = 6M - Q1, Q3 = 9M - 6M, Q4 = FY - 9M.

Rules (spec §3): a filed quarter always wins; both inputs or nothing, never chained from a derived
row; only money flow concepts (``kind == "money"``, not instant: a per-share figure does not
subtract); a negative difference is kept; only year-to-date chains pair (a fiscal year's
second-half 6-month row never pairs with the Q3 sharing its start). A derived row is known when
both of its inputs are: it takes ``known_at``, ``filing_ref`` and ``source_doc_id`` from
whichever selected input vintage is known last. Selection rows carry their latest vintage, so
that is usually a re-filing (next year's comparative) rather than the first publication;
summaries date a derived value by the later of its inputs' FIRST filings instead
(``concepts.summaries``). A derived span outside F1's quarterly band is no quarter and is not
produced (``quarters:not_a_quarter``). Competing derivations of one quarter that disagree beyond
the published rounding give none (``quarters:ambiguous``, spec 13 D4 with rounding tolerance).
The store is never touched.
"""
from __future__ import annotations

from collections import Counter
import itertools
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from company_corpus.concepts.dictionary import Dictionary, load_dictionary
from company_corpus.concepts.summaries import (F1_DURATION_BANDS, _derived_inputs,
                                               derived_formula)
from company_corpus import financials
from company_corpus.financials import PeriodSummary, compute_derived

__all__ = ["AMBIGUOUS", "FORMULA_Q2", "FORMULA_Q3", "FORMULA_Q4", "PAIRS", "QUARTER_BAND",
           "ambiguous_quarters", "hidden_semiannual", "metrics_from_ambiguous",
           "metrics_from_derived",
           "with_derived_quarters"]

FORMULA_Q2 = "6M - Q1"
FORMULA_Q3 = "9M - 6M"
FORMULA_Q4 = "FY - 9M"
#: (earlier frequency, later frequency, formula): the quarter is later - earlier, ending at the
#: later row's ``valid_date`` and starting the day after the earlier row's.
PAIRS: tuple[tuple[str, str, str], ...] = (
    ("quarterly", "semiannual", FORMULA_Q2),
    ("semiannual", "ytd9", FORMULA_Q3),
    ("ytd9", "annual", FORMULA_Q4),
)
#: A derived span (days = end - start + 1) must fall in F1's quarterly band.
QUARTER_BAND: tuple[int, int] = next((lo, hi) for f, lo, hi in F1_DURATION_BANDS
                                     if f == "quarterly")
#: A rounding unit is one of the published figure's: candidates of a quarter agree when their
#: spread is at most ``ROUNDING_UNITS`` units (``_rounding_unit`` of the key's input values).
ROUNDING_UNITS: int = 1
#: The inferred rounding unit never exceeds this (whole millions).
ROUNDING_CAP: int = 10**6
#: The marker of a quarter whose competing derivations disagree (``derived`` of a gap row).
AMBIGUOUS = "ambiguous"
_LOCATION = "derived"
#: The provenance a derived row takes from the input known last.
_KNOWN = ("known_at", "filing_ref", "source_doc_id", "review_status")
_TAG_PREFIX = "derived:"


def _utc(at: datetime) -> datetime:
    """A naive ``known_at`` is UTC, as the store writes it (so naive and aware rows compare)."""
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _eligible(d: Dictionary) -> set[str]:
    return {k for k, c in d.concepts.items() if c.kind == "money" and not c.instant}


def _quarter_key(r: dict) -> tuple:
    """One quarter of one concept, per unit (TASK-62: a filer that changed presentation
    currency has a quarter in each currency, each derived from inputs in that currency)."""
    return (r["concept"], r["entity_scheme"], r["entity_value"], r["basis"], r["source_code"],
            r["unit"], r["valid_date"])


def _derived_order(r: dict) -> tuple:
    """The order of the derived quarters (and of the ambiguity records and gap rows)."""
    return (r["concept"], r["valid_date"], r["entity_scheme"], r["entity_value"], r["basis"],
            r["source_code"], r["unit"])


def with_derived_quarters(rows: Iterable[dict], dictionary: Dictionary | None = None, *,
                          counters: Counter | None = None) -> list[dict]:
    """``rows`` (selection rows of one issuer) unchanged and in order, then the derived quarters
    sorted by concept and ``valid_date``.

    Inputs pair when they share ``(concept, entity, basis, source_code, unit, period_start)``:
    the fiscal year's start; for a ``chain_first`` concept, also ``original_tag``. A quarter already present for the concept, entity, basis, source, unit and
    ``valid_date`` (filed or derived by an earlier pass) is never derived again, so the function
    is idempotent. That check comes before the band: an out-of-band pair whose quarter is
    already there counts nothing in ``quarters:not_a_quarter``.

    Competing derivations (spec 13 D4): every candidate of a quarter key (all ``PAIRS``, all input
    pairs, e.g. ``9M - 6M`` and ``FY - 9M`` across a fiscal-year change, or two entities' spans
    in a merger year) is collected first, then emitted. Candidates whose spread exceeds
    ``ROUNDING_UNITS`` rounding units of their inputs give no row (``quarters:ambiguous``, one
    per key); equal or within-rounding candidates agree (the latter counted in
    ``quarters:agreed_within_rounding``) and give one row: the smallest by (formula order in
    ``PAIRS``, earlier input ``valid_date``, earlier input ``period_start``, later input
    ``filing_ref``, later input ``source_doc_id``), then, as a total-order fallback outside the
    spec, the earlier input's ``filing_ref``, the derived ``known_at``, the later input's
    ``original_tag`` and ``unit``. So the derived rows do not depend on the input row order. A
    candidate that fails the H2 or band check counts there even when another candidate of its
    key is kept.

    Only year-to-date chains pair, whose earlier input starts at the fiscal-year start. An H2
    6-month row (starting strictly inside a ``ytd9`` span or a fiscal year of the entity, any
    concept) and the Q3 sharing its start are no 6M and Q1: skipped
    (``quarters:not_year_to_date``); the Q4 then comes from FY - 9M when both are filed. An H2
    with neither its 9 months nor its fiscal year filed is not recognised.

    A derived quarter is never an input (never chained): a row with a ``derived`` value, or whose
    ``original_tag`` starts with ``derived:`` (should a projection drop the ``derived`` key). A
    same-period derived *total* of the selection (``location`` derived, ``original_tag``
    ``computed:<tag>``) is a filed-period value and IS a valid input.

    A derived row copies its later input and takes ``known_at``, ``filing_ref``,
    ``source_doc_id`` and ``review_status`` from whichever of the two selected input rows is known
    last (the later input on a tie). Those are the selected vintages, usually a re-filing such as
    next year's comparative, not the inputs' first filings. It then sets ``frequency``
    (quarterly), ``period_start``, ``value``, ``location`` (derived), ``original_tag``
    (``derived:`` + the later input's) and ``derived`` (the formula). ``conflict`` is the OR of
    the inputs' and ``on_statement`` the AND: more truthful than the blanket FALSE/TRUE of the
    derived totals (spec §4 reuses their convention for ``location`` and ``original_tag`` only).
    ``broad_definition`` is the OR of the inputs' (TASK-63; a row without the key reads False): a
    FY from a broad line less a 9M from the narrow one mixes the two scopes.
    Filed rows carry no ``derived`` key.
    """
    d = dictionary if dictionary is not None else load_dictionary()
    counters = counters if counters is not None else Counter()
    rows = list(rows)
    out: list[dict] = []
    # phase 2: one row per key whose candidates agree; none where they disagree
    for found in _candidates(rows, d, counters).values():
        if not _agree(found):
            counters["quarters:ambiguous"] += 1
            continue
        if len({q["value"] for _, q, _, _ in found}) > 1:
            counters["quarters:agreed_within_rounding"] += 1
        out.append(min(found, key=lambda c: c[0])[1])
    out.sort(key=_derived_order)
    return rows + out


def _candidate_record(cand: tuple[tuple, dict, dict, dict]) -> dict:
    _, q, later, earlier = cand
    return {"value": q["value"], "formula": q["derived"], "period_start": q["period_start"],
            "inputs": [{k: x.get(k) for k in _INPUT_FIELDS} for x in (later, earlier)]}


_INPUT_FIELDS = ("frequency", "period_start", "valid_date", "value", "original_tag",
                 "filing_ref", "source_doc_id", "known_at", "broad_definition")


def _ambiguities(rows: list[dict], d: Dictionary) -> list[tuple[dict, list[dict], dict]]:
    """Each quarter key whose candidates disagree (the keys :func:`with_derived_quarters` drops),
    as ``(record, candidate derived rows, seen)``, sorted like derived rows; candidates in D4
    order; ``seen`` the candidate row that makes the ambiguity visible (the record's
    ``known_at``, ``filing_ref`` and ``source_doc_id`` are its). Uses :func:`_candidates` with a
    throwaway counter."""
    out = []
    for found in _candidates(rows, d, Counter()).values():
        if _agree(found):
            continue
        found = sorted(found, key=lambda c: c[0])
        by_known = sorted(found, key=lambda c: (_utc(c[1]["known_at"]), c[0]))
        # the first prefix (by known_at) whose candidates do not agree: its last one is the
        # candidate that makes the ambiguity visible
        seen = next(by_known[n - 1] for n in range(2, len(by_known) + 1)
                    if not _agree(by_known[:n]))[1]
        key = found[0][1]
        rec = {k: key[k] for k in ("concept", "entity_scheme", "entity_value", "basis",
                                   "source_code", "unit", "valid_date")}
        rec.update(frequency="quarterly", known_at=seen["known_at"],
                   filing_ref=seen.get("filing_ref"), source_doc_id=seen.get("source_doc_id"),
                   candidates=[_candidate_record(c) for c in found])
        out.append((rec, [c[1] for c in found], seen))
    out.sort(key=lambda t: _derived_order(t[0]))
    return out


def ambiguous_quarters(rows: Iterable[dict], dictionary: Dictionary | None = None) -> list[dict]:
    """The ambiguity records of ``rows`` (selection rows of one issuer): one per quarter key
    whose competing derivations disagree beyond the published rounding, which
    :func:`with_derived_quarters` leaves out (spec 14 §5.2). Sorted like its derived rows.

    A record holds the key fields (``concept``, ``entity_scheme``, ``entity_value``, ``basis``,
    ``source_code``, ``unit``, ``valid_date``, ``frequency`` quarterly); ``known_at``,
    ``filing_ref`` and ``source_doc_id``, from the candidate that first makes two candidates
    (sorted by their own ``known_at``) disagree; and ``candidates`` in D4 order, each with
    ``value``, ``formula``, ``period_start`` and ``inputs`` (later then earlier: ``frequency``,
    ``period_start``, ``valid_date``, ``value``, ``original_tag``, ``filing_ref``,
    ``source_doc_id``, ``known_at``). Nothing is picked.

    As of a date: pass the selection known then. An ambiguity appears from the date its second,
    disagreeing input is selected; before that the quarter is an ordinary derived row.
    """
    d = dictionary if dictionary is not None else load_dictionary()
    return [rec for rec, _, _ in _ambiguities(list(rows), d)]


def _rounding_unit(values: Iterable[Decimal | float | int]) -> int:
    """The power of ten the values are all multiples of, at most ``ROUNDING_CAP``: the published
    rounding (whole millions, thousands...) inferred from the figures, as rows carry no XBRL
    ``decimals``. 1 when a value is not integral or no value is non-zero."""
    values = [v for v in values if v]
    if not values or any(v != int(v) for v in values):
        return 1
    unit = ROUNDING_CAP
    for v in values:
        while unit > 1 and int(v) % unit:
            unit //= 10
    return unit


def _agree(found: list[tuple[tuple, dict, dict, dict]]) -> bool:
    """True when the spread of the candidates' values is within ``ROUNDING_UNITS`` rounding units
    of every input value of the key."""
    vals = [q["value"] for _, q, _, _ in found]
    unit = _rounding_unit(x["value"] for _, _, later, earlier in found for x in (later, earlier))
    return max(vals) - min(vals) <= ROUNDING_UNITS * unit


def _candidates(rows: list[dict], d: Dictionary,
                counters: Counter) -> dict[tuple, list[tuple[tuple, dict, dict, dict]]]:
    """Phase 1 of :func:`with_derived_quarters`: every candidate derivation per quarter key,
    whatever the row order, as ``(order, derived_row, later_input, earlier_input)``. Counts
    ``quarters:not_year_to_date``, ``quarters:not_a_quarter`` and ``quarters:mixed_tags``: a
    ``chain_first`` concept (dictionary ``rank``) ranks a total in a note above a part on the face,
    so its year and its year-to-date can come from different tags (an SG&A total less a G&A line):
    its inputs pair only under one tag."""
    eligible = _eligible(d)
    one_tag = {e.concept for t in d.tables for e in t.entries.values() if e.rank == "chain_first"}
    have = {_quarter_key(r) for r in rows if r["frequency"] == "quarterly"}
    groups: dict[tuple, dict[str, list[dict]]] = {}
    for r in rows:
        if (r.get("derived") is not None or str(r.get("original_tag") or "").startswith(_TAG_PREFIX)
                or r["concept"] not in eligible
                or r.get("period_start") is None or r.get("value") is None):
            continue
        key = (r["concept"], r["entity_scheme"], r["entity_value"], r["basis"], r["source_code"],
               r["unit"], r["period_start"])
        groups.setdefault(key, {}).setdefault(r["frequency"], []).append(r)
    lo, hi = QUARTER_BAND
    within = _within_year_spans(rows)
    candidates: dict[tuple, list[tuple[tuple, dict, dict, dict]]] = {}
    for by_freq in groups.values():
        for rank, (earlier_f, later_f, formula) in enumerate(PAIRS):
            for later in by_freq.get(later_f, ()):
                for earlier in by_freq.get(earlier_f, ()):
                    if _quarter_key(later) in have:
                        continue
                    if later["concept"] in one_tag and later.get("original_tag") != earlier.get(
                            "original_tag"):
                        counters["quarters:mixed_tags"] += 1
                        continue
                    if later_f == "semiannual" and _second_half(later, within):
                        counters["quarters:not_year_to_date"] += 1
                        continue
                    start = earlier["valid_date"] + timedelta(days=1)
                    if not lo <= (later["valid_date"] - start).days + 1 <= hi:
                        counters["quarters:not_a_quarter"] += 1
                        continue
                    q = dict(later)
                    if _utc(earlier["known_at"]) > _utc(later["known_at"]):
                        q.update({k: earlier.get(k) for k in _KNOWN if k in earlier or k in q})
                    q.update(frequency="quarterly", period_start=start,
                             value=later["value"] - earlier["value"], location=_LOCATION,
                             original_tag=_TAG_PREFIX + later["original_tag"], derived=formula,
                             conflict=bool(earlier.get("conflict")) or bool(later.get("conflict")),
                             on_statement=bool(earlier.get("on_statement"))
                             and bool(later.get("on_statement")),
                             broad_definition=bool(earlier.get("broad_definition"))
                             or bool(later.get("broad_definition")))
                    order = (rank, earlier["valid_date"], earlier["period_start"],
                             str(later.get("filing_ref") or ""),
                             str(later.get("source_doc_id") or ""),
                             # total-order fallback (not in spec D4): equal rows either way
                             str(earlier.get("filing_ref") or ""), _utc(q["known_at"]),
                             str(later.get("original_tag") or ""), str(later["unit"]))
                    candidates.setdefault(_quarter_key(q), []).append((order, q, later, earlier))
    return candidates


def _within_year_spans(rows: list[dict]) -> dict[tuple[str, str], set[tuple[date, date]]]:
    """Per entity, the ``(period_start, valid_date)`` spans that start at a fiscal-year start: its
    ``ytd9`` rows and its fiscal years, any concept. A 6-month row starting strictly inside one
    is a fiscal year's second half (H2), no year-to-date input. The annual band alone does not
    mark fiscal years: some issuers also file trailing-twelve-month spans (Amazon), so an annual
    span that overlaps another annual span of the entity is left out (its 6-month rows then pair
    as before)."""
    nine: dict[tuple, set[tuple[date, date]]] = {}
    annual: dict[tuple, set[tuple[date, date]]] = {}
    for r in rows:
        if r.get("period_start") is None or r["frequency"] not in ("ytd9", "annual"):
            continue
        spans = nine if r["frequency"] == "ytd9" else annual
        spans.setdefault((r["entity_scheme"], r["entity_value"]), set()).add(
            (r["period_start"], r["valid_date"]))
    out = {ent: set(spans) for ent, spans in nine.items()}
    for ent, spans in annual.items():
        out.setdefault(ent, set()).update(
            (a, b) for a, b in spans
            if not any((c, d) != (a, b) and c <= b and a <= d for c, d in spans))
    return out


def _second_half(r: dict, spans: dict[tuple[str, str], set[tuple[date, date]]]) -> bool:
    start = r["period_start"]
    return any(lo < start <= hi for lo, hi in spans.get((r["entity_scheme"], r["entity_value"]),
                                                       ()))


def hidden_semiannual(rows: Iterable[dict]) -> set[date]:
    """The ``valid_date`` values of ``semiannual`` rows that are redundant with a quarter and
    leave the default output (spec 13 R0/R1: hide only what is redundant, what fills a gap stays
    visible; a hidden 6-month row stays available as filed).

    Expects ONE issuer's rows including their derived quarters (the output of
    :func:`with_derived_quarters`, or of ``concepts.summaries.with_quarters``, which also restores
    dropped formulas); the result carries dates only, and rows of another
    ``(entity_scheme, entity_value)`` never hide. A 6-month end is hidden when a ``quarterly`` row
    of the entity (any concept, basis or source) ends on that exact date and is:

    - filed (``derived_formula`` None), or
    - derived in a fiscal year with at least one filed quarter: the span
      ``[period_start, valid_date]`` of its later input (the 6M, 9M or FY row it was computed
      from) holds a filed ``quarterly`` row of the entity.

    A fiscal year's second half (a 6-month row starting strictly inside a fiscal-year span of the
    entity, see :func:`_within_year_spans`) is also hidden when that span holds a filed
    ``quarterly`` row of the entity AND the entity has a ``quarterly`` row (filed or derived)
    starting on the H2's ``period_start`` and one ending on its ``valid_date``, i.e. its Q3 and Q4
    cover it (spec 14 §5.5, agent's call delegated by Marc). The H2 of a quarterly filer missing
    its Q3 or Q4 stays visible, as it lets a reader infer the missing quarter, unless the
    derived-quarter rule above hides it (a derived Q4 at that end in a year with a filed
    quarter); this reverses spec 13 ruling T2-2.

    So a quarterly filer's H1 is hidden, and so is its H2 when Q3 and Q4 (derived Q4 at the
    fiscal year-end from a 9M) cover it; a semiannual reporter that also files a 9M keeps its
    H1/H2 (its derived Q3/Q4 sit in years without a filed quarter); a year missing its Q1 keeps
    its 6M (no derived Q2). A derived row whose formula or later input is unknown
    (``DERIVED_UNKNOWN``) never hides.
    """
    rows = list(rows)
    semi_ends = {(r["entity_scheme"], r["entity_value"], r["valid_date"])
                 for r in rows if r["frequency"] == "semiannual"}
    filed: dict[tuple[str, str], list[tuple[date | None, date]]] = {}
    filed_ends: set[tuple[str, str, date]] = set()
    q_starts: set[tuple[str, str, date]] = set()  # quarterly rows, filed or derived
    q_ends: set[tuple[str, str, date]] = set()
    derived_at: dict[tuple[str, str, date], list[dict]] = {}
    for r in rows:
        if r["frequency"] != "quarterly":
            continue
        key = (r["entity_scheme"], r["entity_value"], r["valid_date"])
        q_ends.add(key)
        if r.get("period_start") is not None:
            q_starts.add((key[0], key[1], r["period_start"]))
        if derived_formula(r) is None:
            filed.setdefault(key[:2], []).append((r.get("period_start"), r["valid_date"]))
            filed_ends.add(key)
        elif key in semi_ends:
            derived_at.setdefault(key, []).append(r)

    def in_year_with_filed_quarter(q: dict) -> bool:
        later = _derived_inputs(q, rows)[0][3]
        if later is q or later.get("period_start") is None:
            return False
        lo, hi = later["period_start"], later["valid_date"]
        return any(s is not None and s >= lo and e <= hi
                   for s, e in filed.get((q["entity_scheme"], q["entity_value"]), ()))

    # fiscal-year spans holding a filed quarter, built once: their second halves are redundant
    spans = _within_year_spans(rows) if filed else {}
    years_with_filed = {ent: {(lo, hi) for lo, hi in ent_spans
                              if any(s is not None and s >= lo and e <= hi for s, e in filed[ent])}
                        for ent, ent_spans in spans.items() if ent in filed}
    second_halves = {(r["entity_scheme"], r["entity_value"], r["valid_date"]) for r in rows
                     if r["frequency"] == "semiannual" and r.get("period_start") is not None
                     and _second_half(r, years_with_filed)
                     and (r["entity_scheme"], r["entity_value"], r["period_start"]) in q_starts
                     and (r["entity_scheme"], r["entity_value"], r["valid_date"]) in q_ends}
    # filed quarters first; derived ones only where needed, stopping at the first that hides
    return {end for ent_s, ent_v, end in semi_ends
            if (ent_s, ent_v, end) in filed_ends or (ent_s, ent_v, end) in second_halves
            or any(in_year_with_filed_quarter(q) for q in derived_at.get((ent_s, ent_v, end), ()))}


def metrics_from_derived(summary: PeriodSummary) -> frozenset[str]:
    """Keys of ``summary.derived`` that rest on a derived quarter (spec rule 8): the metric's
    value differs, or the metric disappears, when :func:`compute_derived` runs on the summary's
    values without the entries whose ``derived`` is not None (a value with no ``derived`` key
    counts as filed). By this definition a metric that reads a derived input but whose value
    does not move without it (e.g. a derived component worth 0, or a derived total equal to its
    filed fallback) is not marked. Empty when no value is derived.
    """
    return _moves_without(summary, lambda v: v.get("derived") is None)


def metrics_from_broad(summary: PeriodSummary) -> frozenset[str]:
    """Keys of ``summary.derived`` that rest on a broad-definition value (TASK-63: capex from the
    IFRS combined line): the metric's value differs, or the metric disappears, without the
    values whose ``broad_definition`` is true. Same definition as :func:`metrics_from_derived`."""
    return _moves_without(summary, lambda v: not v.get("broad_definition"))


def _moves_without(summary: PeriodSummary, keep) -> frozenset[str]:
    kept = {k: v for k, v in summary.values.items() if keep(v)}
    if len(kept) == len(summary.values):
        return frozenset()
    full = summary.derived
    without = compute_derived(kept, summary.frequency, summary.currency, summary.is_financial,
                              summary.debt_rule)
    return frozenset(k for k, m in full.items()
                     if k not in without or without[k].get("value") != m.get("value"))


def metrics_from_ambiguous(summary: PeriodSummary, alternatives: Mapping[str, Sequence[dict]]
                           ) -> dict[str, tuple[str, ...]]:
    """Point-in-time metrics of ``summary`` left without a value that rest on ambiguous
    concepts (spec 14 §5.3). ``alternatives`` maps a concept with no value (competing
    derivations disagree) to its candidate entries, shaped like ``summary.values``. Nothing
    picks a candidate: this only marks. Sorted by metric key; the input is not modified.

    A metric is marked when, without the ambiguous concepts, it is absent or None, and with
    some combination of one candidate per concept it is present and not None. It then holds
    the concepts whose insertion changes that metric (leave-one-out: dropping one concept from
    that combination loses the metric), sorted; all of them when none can be isolated. A metric
    missing another input stays unmarked.

    The combinations are bounded by ``financials.MAX_COMBINATIONS`` (read at call time). Past
    it, metrics are detected under probes, in order: for each candidate index i, every
    ambiguous concept at its i-th candidate (clamped to its last), then every concept at a
    placeholder value of 1.0 (structural, as TTM finds ``financials._flows_read``). A metric
    present under any probe is possibly present (a superset of the first-candidate and the
    placeholder detections), and reads the concepts whose removal loses it under the first
    probe where it is present. The search runs per metric over that subset alone (the other
    concepts held at that probe, so a fallback input such as ``cash`` else
    ``cash_and_st_investments`` does not hide it); when the subset is itself past the bound,
    the metric is marked with it without trying. A metric present under no probe stays
    unmarked; one present with no concept to isolate points to all of them. So a metric never
    points to an ambiguous concept it does not read, and none is missed because its first
    candidate (e.g. 0) or the placeholder's magnitude against the real inputs gives no value.
    """
    concepts = sorted(c for c, cands in alternatives.items() if cands)
    if not concepts:
        return {}
    base = {k: v for k, v in summary.values.items() if k not in alternatives}

    def derive(values: dict) -> set[str]:
        d = compute_derived(values, summary.frequency, summary.currency, summary.is_financial,
                            summary.debt_rule)
        return {k for k, m in d.items() if m.get("value") is not None}

    absent = derive(base)

    def needs(key: str, values: dict, among: Sequence[str]) -> tuple[str, ...]:
        return tuple(c for c in among
                     if key not in derive({k: v for k, v in values.items() if k != c}))

    def search(among: Sequence[str], fixed: dict, only: str | None = None
               ) -> dict[str, tuple[str, ...]]:
        found: dict[str, tuple[str, ...]] = {}
        for combo in itertools.product(*(alternatives[c] for c in among)):
            values = {**base, **fixed, **dict(zip(among, combo))}
            for key in derive(values):
                if key in absent or key in found or (only is not None and key != only):
                    continue
                found[key] = needs(key, values, among)
        return found

    names = tuple(concepts)
    bound = financials.MAX_COMBINATIONS
    out: dict[str, tuple[str, ...]] = {}
    if math.prod(len(alternatives[c]) for c in concepts) <= bound:
        out = {k: kept or names for k, kept in search(concepts, {}).items()}
        return dict(sorted(out.items()))
    # probes, in order: every concept at its i-th candidate (clamped to its last), then a
    # placeholder (the shape of its first candidate, value 1.0; copies, the inputs stay
    # untouched). A metric present under any probe is possibly present; its read-set is taken
    # under the first probe where it is present, so neither a candidate's value (0 or negative)
    # nor the placeholder's magnitude against real inputs hides it.
    probes = [{c: alternatives[c][min(i, len(alternatives[c]) - 1)] for c in concepts}
              for i in range(max(len(alternatives[c]) for c in concepts))]
    probes.append({c: {**alternatives[c][0], "value": 1.0} for c in concepts})
    first_probe: dict[str, dict] = {}
    for probe in probes:
        for key in derive({**base, **probe}) - absent:
            first_probe.setdefault(key, probe)
    for key in sorted(first_probe):
        probe = first_probe[key]
        subset = needs(key, {**base, **probe}, concepts)
        if not subset:
            out[key] = names
        elif math.prod(len(alternatives[c]) for c in subset) > bound:
            out[key] = subset
        else:
            others = {c: v for c, v in probe.items() if c not in subset}
            found = search(subset, others, only=key).get(key)
            if found is not None:
                out[key] = found or subset
    return dict(sorted(out.items()))
