"""The fundamentals view of one issuer: what a reader shows from its concepts and ratios.

:func:`fundamentals_rows` turns one issuer's selection rows and period summaries into the rows a
fundamentals reader outputs; the MCP's ``companies_fundamentals`` adopts it, so the rules below
live in company-corpus only and cannot diverge between readers (spec 13 R5).

Applied inside, following spec 13 R0 (hide only what is redundant; what fills a gap stays
visible; hiding never deletes, a hidden 6-month row stays available as filed):

- the derived quarters (:func:`~company_corpus.concepts.summaries.with_quarters`, idempotent);
- R1 hiding: a 6-month period end redundant with a quarter
  (:func:`~company_corpus.concepts.quarters.hidden_semiannual`) leaves the concept rows and the
  metric rows alike; ``ytd9`` rows (derivation inputs only) are never output; every instant
  (balance) row is output, whatever its date;
- R4: every concept row carries its period's ``period_published`` / ``period_accession``;
- metric rows with a None value are not output, except gap rows; a metric resting on a derived
  quarter is marked :data:`DERIVED_INPUT` (point-in-time via
  :func:`~company_corpus.concepts.quarters.metrics_from_derived`, TTM via
  ``PeriodSummary.ttm_from_derived``, spec 13 R3);
- explained gaps (spec 14 §5.4): a quarter whose competing derivations disagree
  (:func:`~company_corpus.concepts.quarters.ambiguous_quarters`) is a concept gap row
  (``derived`` :data:`AMBIGUOUS`, no value, its ``candidates``), and a metric that would have a
  value with one of its candidates is a metric gap row (``derived`` :data:`AMBIGUOUS_INPUT`, no
  value, ``ambiguous_inputs`` pointing to those quarters). Nothing picks a candidate.

One issuer only: rows of several ``(entity_scheme, entity_value)`` are refused.

Left to the caller: identity columns (cik, name), origin, concept/metric/frequency/date-range
filters (including "a duration frequency brings the instants dated at its period ends", which
depends on the frequency filter), sorting, paging and size caps.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from ..financials import (DERIVED_BY_KEY, DERIVED_INPUT, DERIVED_TTM_BY_KEY, PeriodSummary,
                          _metric_unit, _sector_relevant)
from .currency import hiding_rows, row_currency
from .dictionary import Dictionary, load_dictionary
from .quarters import (AMBIGUOUS, _ambiguities, _derived_order, hidden_semiannual,
                       metrics_from_ambiguous, metrics_from_broad, metrics_from_derived)
from .summaries import _value, derived_formula, with_quarters

__all__ = ["AMBIGUOUS", "AMBIGUOUS_INPUT", "DERIVED_INPUT", "KIND_CONCEPT", "KIND_METRIC",
           "KIND_RESTATED_CONCEPT", "KIND_RESTATED_METRIC", "fundamentals_rows"]

#: The ``derived`` marker of a metric gap row: the metric needs an ambiguous quarter (spec 14
#: §5.4); its ``ambiguous_inputs`` say which.
AMBIGUOUS_INPUT = "ambiguous input"
KIND_CONCEPT = "concept"
KIND_METRIC = "metric"
#: TASK-62, with ``include_restated``: the rows of the restated series
KIND_RESTATED_CONCEPT = "restated_concept"
KIND_RESTATED_METRIC = "restated_metric"
#: frequencies never output: derivation inputs only (the derived quarters, TTM)
_DERIVATION_ONLY = frozenset({"ytd9"})
#: PeriodSummary frequency labels -> the store's
_STORE_FREQUENCY = {"semi-annual": "semiannual"}


def _store_frequency(summary: PeriodSummary) -> str:
    return _STORE_FREQUENCY.get(summary.frequency, summary.frequency)


def _period_index(summaries: list[PeriodSummary]):
    """Summaries by ``(period_end, store frequency)`` (the first one on a duplicate key), and for
    instants by ``period_end``: the earliest ``publication_date``, the annual one on a tie (spec
    13 R4, agent's call); a summary without a publication date comes last."""
    by_period: dict[tuple[date, str], PeriodSummary] = {}
    by_end: dict[date, PeriodSummary] = {}
    for s in summaries:
        if s.period_end is None:
            continue
        by_period.setdefault((s.period_end, _store_frequency(s)), s)
        best = by_end.get(s.period_end)
        if best is None or _instant_rank(s) < _instant_rank(best):
            by_end[s.period_end] = s
    return by_period, by_end


def _instant_rank(s: PeriodSummary) -> tuple:
    return (s.publication_date is None, s.publication_date or date.min, s.frequency != "annual")


def _concept_rows(rows: list[dict], summaries: list[PeriodSummary],
                  hidden: set[date]) -> list[dict]:
    by_period, by_end = _period_index(summaries)
    out = []
    for r in rows:
        freq = r["frequency"]
        if freq in _DERIVATION_ONLY or (freq == "semiannual" and r["valid_date"] in hidden):
            continue
        period = (by_end.get(r["valid_date"]) if freq == "instant"
                  else by_period.get((r["valid_date"], freq)))
        out.append({**r, "kind": KIND_CONCEPT, "derived": derived_formula(r),
                    "broad_definition": bool(r.get("broad_definition")),
                    "period_published": period.publication_date if period else None,
                    "period_accession": (period.accession or None) if period else None})
    return out


def _gap_rows(ambiguities: list[tuple[dict, list[dict], dict]]) -> list[dict]:
    """The concept gap rows (spec 14 §5.4) of ``_ambiguities``' records, shaped as
    :func:`with_quarters` rows, with every key a selection row has: no value, no start (the
    candidates may start on different days), ``conflict`` and ``broad_definition`` the OR and
    ``on_statement`` the AND of all the candidates' inputs, ``review_status`` and ``dictionary_version`` from the candidate
    that makes the gap visible (as its ``known_at``, ``filing_ref`` and ``source_doc_id``; a
    candidate takes them from its inputs)."""
    return [{**rec, "value": None, "period_start": None, "derived": AMBIGUOUS,
             "location": "derived", "original_tag": None,
             "conflict": any(bool(c.get("conflict")) for c in cands),
             "on_statement": all(bool(c.get("on_statement")) for c in cands),
             "broad_definition": any(bool(c.get("broad_definition")) for c in cands),
             "review_status": seen.get("review_status"),
             "dictionary_version": seen.get("dictionary_version")}
            for rec, cands, seen in ambiguities]


def _point_in_time_gaps(ambiguities: list[tuple[dict, list[dict], dict]], d: Dictionary
                        ) -> dict[date, dict[str, list[dict]]]:
    """Per quarter end, each ambiguous concept's candidates as summary values (the
    ``alternatives`` of :func:`~company_corpus.concepts.quarters.metrics_from_ambiguous`); keys of
    two units on one date pool their candidates."""
    namespaces = sorted({t.ns for t in d.tag_specs().values()})
    out: dict[date, dict[str, list[dict]]] = {}
    for rec, cands, _ in ambiguities:
        out.setdefault(rec["valid_date"], {}).setdefault(rec["concept"], []).extend(
            _value(c, d, namespaces) for c in cands)
    return out


def _gap_metric(s: PeriodSummary, key: str, is_ttm: bool) -> tuple[str | None, str | None]:
    """A gap metric's label and unit, from its definition (as ``compute_derived`` and
    ``compute_ttm_derived`` set them: a point-in-time monetary unit takes the summary's currency);
    None for both on a key outside the catalogue."""
    m = (DERIVED_TTM_BY_KEY if is_ttm else DERIVED_BY_KEY).get(key)
    if m is None:
        return None, None
    return m.label, m.unit if is_ttm else _metric_unit(m, s.currency)


def _metric_rows(summaries: list[PeriodSummary], hidden: set[date],
                 entity: tuple[str | None, str | None],
                 alternatives: dict[date, dict[str, list[dict]]]) -> list[dict]:
    out = []
    for s in summaries:
        freq = _store_frequency(s)
        if s.period_end is None or (freq == "semiannual" and s.period_end in hidden):
            continue
        marks = (metrics_from_derived(s), getattr(s, "ttm_from_derived", frozenset()))
        broad = (metrics_from_broad(s), getattr(s, "ttm_from_broad", frozenset()))
        alt = alternatives.get(s.period_end) if freq == "quarterly" else None
        pit_gaps = ({k: [(c, s.period_end) for c in cs]
                     for k, cs in metrics_from_ambiguous(s, alt).items()} if alt else {})
        gaps = (pit_gaps, getattr(s, "ttm_ambiguous", None) or {})
        for is_ttm, block in ((False, s.derived), (True, s.ttm)):
            base = {"kind": KIND_METRIC, "entity_scheme": entity[0], "entity_value": entity[1],
                    "period_end": s.period_end, "frequency": freq}
            for key, m in block.items():
                if m.get("value") is None:
                    continue
                out.append({**base, "key": key, "label": m.get("label"), "value": m["value"],
                            "unit": m.get("unit"), "ttm": is_ttm,
                            "sector_relevant": m.get("sector_relevant"),
                            "derived": DERIVED_INPUT if key in marks[is_ttm] else None,
                            "broad_definition": key in broad[is_ttm]})
            for key, inputs in sorted(gaps[is_ttm].items()):
                if block.get(key, {}).get("value") is not None:
                    continue  # a metric with a value is never also a gap
                label, unit = _gap_metric(s, key, is_ttm)
                out.append({**base, "key": key, "label": label, "value": None, "unit": unit,
                            "ttm": is_ttm,
                            "sector_relevant": _sector_relevant(s.is_financial, key),
                            "derived": AMBIGUOUS_INPUT,
                            "broad_definition": False,
                            "ambiguous_inputs": [{"concept": c, "period_end": end}
                                                 for c, end in inputs]})
    return out


def _one_entity(rows: list[dict]) -> tuple[str | None, str | None]:
    entities = {(r.get("entity_scheme"), r.get("entity_value")) for r in rows}
    if len(entities) > 1:
        raise ValueError(f"fundamentals_rows expects one entity, got {len(entities)}: "
                         f"{sorted(entities, key=repr)}")
    return next(iter(entities), (None, None))


def fundamentals_rows(rows: Iterable[dict], summaries: Iterable[PeriodSummary], *,
                      dictionary: Dictionary | None = None,
                      include_restated: bool = False) -> list[dict]:
    """One issuer's fundamentals view (spec 13 R4, R5): concept rows, then metric rows.

    ``rows``: the issuer's selection rows (as ``run_selection`` returns them), with or without
    their derived quarters. ``summaries``: that issuer's
    :func:`~company_corpus.concepts.store_summaries.summaries_from_rows` or
    :func:`~company_corpus.concepts.summaries.build_summaries` (of this version, so the TTM marks
    exist; a summary without ``ttm_from_derived`` gives unmarked TTM rows). ``dictionary`` is
    the one the derived quarters are computed with (default: the packaged one).

    - **Concept rows**, in :func:`~company_corpus.concepts.summaries.with_quarters` order: the
      row's fields plus ``kind`` ``"concept"``, ``derived`` (the formula, None on a filed row)
      and ``period_published`` / ``period_accession``: the summary of the row's own
      ``(valid_date, frequency)``; for an instant, the summary ending on its date with the
      earliest publication (the annual one on a tie); None for both without a summary, and
      ``period_accession`` None for an empty accession. ``ytd9`` rows and hidden 6-month rows
      are left out; every instant is kept.
      A **concept gap row** (spec 14 §5.4) stands for each ambiguous quarter
      (:func:`~company_corpus.concepts.quarters.ambiguous_quarters`). When ``rows`` hold no
      derived quarters, it is placed among the concept rows as a derived row of its key would
      be (the derived tail, in its order); when they already hold them, that tail is part of
      ``rows`` and the gap rows come after the concept rows, in the same order. It holds the
      record's key fields, ``known_at``, ``filing_ref``, ``source_doc_id`` and ``candidates``,
      with ``value`` and ``period_start`` None, ``derived`` :data:`AMBIGUOUS`, ``location``
      ``"derived"``, ``original_tag`` None, ``conflict`` and ``broad_definition`` the OR and
      ``on_statement`` the AND of all its candidates' inputs, ``review_status`` and ``dictionary_version`` from the
      candidate that makes the gap visible, and its period's ``period_published`` /
      ``period_accession`` as any row: every key a selection row has, plus ``candidates``.
      Other concept rows have no ``candidates`` key.
    - **Metric rows**, summaries in the given order (no period end, or a hidden 6-month end,
      skipped), each summary's point-in-time block then its TTM block, values that are not
      None: ``kind`` ``"metric"``, ``entity_scheme`` / ``entity_value`` (the rows' entity, else
      None), ``period_end``, ``frequency`` (store label: ``semiannual``), ``key``,
      ``label``, ``value``, ``unit``, ``ttm``, ``sector_relevant`` and ``derived``:
      :data:`DERIVED_INPUT` when the metric rests on a derived quarter, else None.
      Metric rows with a None value are not output, except gap rows: each block ends with its
      **metric gap rows**, by key, for the metrics that have no value but would have one with a
      candidate of an ambiguous quarter (point-in-time: the quarterly summary of that quarter's
      end, :func:`~company_corpus.concepts.quarters.metrics_from_ambiguous`; TTM:
      ``PeriodSummary.ttm_ambiguous``). Same fields, ``value`` None, ``derived``
      :data:`AMBIGUOUS_INPUT`, ``label`` / ``unit`` from the metric's definition,
      ``sector_relevant`` from the summary's sector, and ``ambiguous_inputs``: the
      ``{"concept", "period_end"}`` quarters it needs (a pointer, not candidates). Other metric
      rows have no ``ambiguous_inputs`` key.

    Currency (TASK-62): the selection holds one row per unit. Only the rows of the published
    series are output, each period in its summary's ``currency``. With ``include_restated``,
    the restated series follows (the periods whose summary has a ``restated`` block): its
    concept rows with ``kind`` :data:`KIND_RESTATED_CONCEPT` and metric rows with ``kind``
    :data:`KIND_RESTATED_METRIC`, same fields, ``period_published`` / ``period_accession``
    those of the restated block. Off by default, so a reader that treats every non-concept row
    as a metric is not misled.

    Raises ``ValueError`` when ``rows`` hold more than one ``(entity_scheme, entity_value)``:
    the view is one issuer's.

    Deterministic: the same input gives the same rows in the same order. The input is not
    modified.
    """
    rows = list(rows)
    summaries = list(summaries)
    entity = _one_entity(rows)
    d = dictionary if dictionary is not None else load_dictionary()
    out = _view(rows, summaries, entity, d)
    if include_restated:
        restated = [s.restated for s in summaries if s.restated is not None]
        for r in _view(rows, restated, entity, d, only_listed=True):
            r["kind"] = KIND_RESTATED_CONCEPT if r["kind"] == KIND_CONCEPT else KIND_RESTATED_METRIC
            out.append(r)
    return out


def _series_filter(summaries: list[PeriodSummary], *, only_listed: bool = False):
    """Which rows belong to one series (TASK-62), applied after the derived quarters are made
    (their inputs, such as 9-month rows, have no summary of their own). A money row is kept when
    its unit's currency is the ``currency`` of the summary of its period (an instant: of a summary
    ending on its date), and, for a period with no summary, the currency of the newest summary;
    rows without a currency are always kept. ``only_listed``: rows of periods without a summary
    are dropped (a restated series has summaries only where the filer restated). One currency:
    every row."""
    by_period, _ = _period_index(summaries)
    at_end: dict[date, set[str]] = {}
    for s in summaries:
        if s.period_end is not None:
            at_end.setdefault(s.period_end, set()).add(s.currency)
    newest = max((s for s in summaries if s.period_end), default=None,
                 key=lambda s: (s.period_end, s.frequency == "annual"))

    def keep(r: dict) -> bool:
        cur = row_currency(r.get("unit"))
        if r["frequency"] == "instant":
            wanted = at_end.get(r["valid_date"])
        else:
            period = by_period.get((r["valid_date"], r["frequency"]))
            wanted = {period.currency} if period is not None else None
        if wanted is None:
            if only_listed:
                return False
            wanted = {newest.currency} if newest else None
        return cur is None or wanted is None or cur in wanted
    return keep


def _view(rows: list[dict], summaries: list[PeriodSummary], entity, d: Dictionary, *,
          only_listed: bool = False) -> list[dict]:
    keep = _series_filter(summaries, only_listed=only_listed)
    quarters = with_quarters(rows, d)
    ambiguities = [a for a in _ambiguities(rows, d) if keep(a[0])]
    n = len(rows)
    base, tail = quarters[:n], quarters[n:]
    # a quarter hides a half-year only when both are in one currency (as the summaries); an
    # ambiguous quarter is no quarter for the hiding, so the gap rows are added after
    currencies = {(s.period_end, _store_frequency(s)): s.currency for s in summaries
                  if s.period_end is not None}
    hidden = hidden_semiannual(hiding_rows([r for r in quarters if keep(r)], currencies))
    if ambiguities:
        # the gap rows join with_quarters' derived tail, in its order: exact for selection rows
        # without derived quarters; rows that already hold them leave an empty tail, so the gap
        # rows then come after the concept rows
        tail = sorted(tail + _gap_rows(ambiguities), key=_derived_order)
    quarters = [r for r in base + tail if keep(r)]
    return (_concept_rows(quarters, summaries, hidden)
            + _metric_rows(summaries, hidden, entity, _point_in_time_gaps(ambiguities, d)))
