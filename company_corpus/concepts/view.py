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
- metric rows with a None value are not output; a metric resting on a derived quarter is marked
  :data:`DERIVED_INPUT` (point-in-time via
  :func:`~company_corpus.concepts.quarters.metrics_from_derived`, TTM via
  ``PeriodSummary.ttm_from_derived``, spec 13 R3).

Left to the caller: identity columns (cik, name), origin, concept/metric/frequency/date-range
filters (including "a duration frequency brings the instants dated at its period ends", which
depends on the frequency filter), sorting, paging and size caps.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from ..financials import DERIVED_INPUT, PeriodSummary
from .dictionary import Dictionary
from .quarters import hidden_semiannual, metrics_from_derived
from .summaries import derived_formula, with_quarters

__all__ = ["DERIVED_INPUT", "KIND_CONCEPT", "KIND_METRIC", "fundamentals_rows"]

KIND_CONCEPT = "concept"
KIND_METRIC = "metric"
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
                    "period_published": period.publication_date if period else None,
                    "period_accession": (period.accession or None) if period else None})
    return out


def _metric_rows(summaries: list[PeriodSummary], hidden: set[date],
                 entity: tuple[str | None, str | None]) -> list[dict]:
    out = []
    for s in summaries:
        freq = _store_frequency(s)
        if s.period_end is None or (freq == "semiannual" and s.period_end in hidden):
            continue
        marks = (metrics_from_derived(s), getattr(s, "ttm_from_derived", frozenset()))
        for is_ttm, block in ((False, s.derived), (True, s.ttm)):
            for key, m in block.items():
                if m.get("value") is None:
                    continue
                out.append({"kind": KIND_METRIC, "entity_scheme": entity[0],
                            "entity_value": entity[1], "period_end": s.period_end,
                            "frequency": freq, "key": key, "label": m.get("label"),
                            "value": m["value"], "unit": m.get("unit"), "ttm": is_ttm,
                            "sector_relevant": m.get("sector_relevant"),
                            "derived": DERIVED_INPUT if key in marks[is_ttm] else None})
    return out


def fundamentals_rows(rows: Iterable[dict], summaries: Iterable[PeriodSummary], *,
                      dictionary: Dictionary | None = None) -> list[dict]:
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
    - **Metric rows**, summaries in the given order (no period end, or a hidden 6-month end,
      skipped), each summary's point-in-time block then its TTM block, values that are not
      None: ``kind`` ``"metric"``, ``entity_scheme`` / ``entity_value`` (from the first input
      row, else None), ``period_end``, ``frequency`` (store label: ``semiannual``), ``key``,
      ``label``, ``value``, ``unit``, ``ttm``, ``sector_relevant`` and ``derived``:
      :data:`DERIVED_INPUT` when the metric rests on a derived quarter, else None.

    Deterministic: the same input gives the same rows in the same order. The input is not
    modified.
    """
    rows = list(rows)
    summaries = list(summaries)
    entity = (rows[0].get("entity_scheme"), rows[0].get("entity_value")) if rows else (None, None)
    quarters = with_quarters(rows, dictionary)
    hidden = hidden_semiannual(quarters)
    return _concept_rows(quarters, summaries, hidden) + _metric_rows(summaries, hidden, entity)
