"""The public fundamentals view (spec 13 R4, R5): concept rows with their period's publication,
then metric rows with their derived-input marks."""
from __future__ import annotations

from dataclasses import fields
from datetime import date
from types import SimpleNamespace

from company_corpus.concepts.quarters import FORMULA_Q4, metrics_from_derived
from company_corpus.concepts.store_summaries import summaries_from_rows
from company_corpus.concepts.view import (DERIVED_INPUT, KIND_CONCEPT, KIND_METRIC,
                                          fundamentals_rows)
from company_corpus.financials import PeriodSummary

from .test_derived_quarters import _ttm_rows_for, row


def _summaries(rows):
    return summaries_from_rows(rows, company="X")


def _period(summaries, end: str, frequency: str):
    (s,) = [s for s in summaries if s.period_end == date.fromisoformat(end)
            and s.frequency == frequency]
    return s


def _concepts(out, concept, end, frequency):
    return [r for r in out if r["kind"] == KIND_CONCEPT and r["concept"] == concept
            and r["valid_date"] == date.fromisoformat(end) and r["frequency"] == frequency]


def _metrics(out, end, frequency):
    return [r for r in out if r["kind"] == KIND_METRIC
            and r["period_end"] == date.fromisoformat(end) and r["frequency"] == frequency]


def _instant(concept, end, known_at, filing_ref, **kw):
    return row(concept, "instant", None, end, 1000, known_at, filing_ref,
               original_tag="us-gaap:Assets", location="BS", **kw)


def _summary(end, frequency, published, accession):
    return PeriodSummary(period_end=date.fromisoformat(end), frequency=frequency,
                         publication_date=date.fromisoformat(published), sec_form="10-K",
                         accession=accession, company="X", company_current="X")


def test_filed_row_gets_its_period_publication():
    rows = _ttm_rows_for((2024,))
    summaries = _summaries(rows)
    out = fundamentals_rows(rows, summaries)
    (q1,) = _concepts(out, "revenue", "2024-03-31", "quarterly")
    s = _period(summaries, "2024-03-31", "quarterly")
    assert q1["derived"] is None
    assert q1["period_published"] == s.publication_date is not None
    assert q1["period_accession"] == s.accession
    assert q1["period_accession"]


def test_derived_row_publication_unchanged():
    rows = _ttm_rows_for((2024,))
    summaries = _summaries(rows)
    out = fundamentals_rows(rows, summaries)
    (q4,) = _concepts(out, "revenue", "2024-12-31", "quarterly")
    s = _period(summaries, "2024-12-31", "quarterly")
    assert q4["derived"] == FORMULA_Q4
    assert (q4["period_published"], q4["period_accession"]) == (s.publication_date,
                                                                s.accession or None)


def test_instant_takes_earliest_summary_annual_on_tie():
    rows = [_instant("assets", "2024-12-31", "2025-02-05", "FY")]
    earliest = [_summary("2024-12-31", "annual", "2025-02-05", "acc-fy"),
                _summary("2024-12-31", "quarterly", "2025-01-20", "acc-q4")]
    (r,) = fundamentals_rows(rows, earliest)
    assert (r["period_published"], r["period_accession"]) == (date(2025, 1, 20), "acc-q4")
    tie = [_summary("2024-12-31", "quarterly", "2025-02-05", "acc-q4"),
           _summary("2024-12-31", "annual", "2025-02-05", "acc-fy")]
    (r,) = fundamentals_rows(rows, tie)
    assert (r["period_published"], r["period_accession"]) == (date(2025, 2, 5), "acc-fy")
    assert r["derived"] is None
    # an empty accession reads as None
    (r,) = fundamentals_rows(rows, [_summary("2024-12-31", "annual", "2025-02-05", "")])
    assert (r["period_published"], r["period_accession"]) == (date(2025, 2, 5), None)


def test_ytd9_and_hidden_6m_not_output_instants_all_output():
    """A Q1 and a 6M (derived Q2: the H1 is hidden), a 9M of another concept (no 6M to derive a
    Q3 from, so no duration period ends at the 9M end) and a balance at that 9M end."""
    rows = [row("revenue", "quarterly", "2024-01-01", "2024-03-31", 100, "2024-05-01", "Q1"),
            row("revenue", "semiannual", "2024-01-01", "2024-06-30", 210, "2024-08-01", "Q2"),
            row("capex", "ytd9", "2024-01-01", "2024-09-30", 30, "2024-11-01", "Q3"),
            _instant("assets", "2024-09-30", "2024-11-01", "Q3")]
    out = fundamentals_rows(rows, _summaries(rows))
    concepts = [r for r in out if r["kind"] == KIND_CONCEPT]
    assert not any(r["frequency"] == "ytd9" for r in concepts)
    assert not _concepts(out, "revenue", "2024-06-30", "semiannual")
    assert _concepts(out, "revenue", "2024-06-30", "quarterly")[0]["derived"] is not None
    assert not any(r["valid_date"] == date(2024, 9, 30) and r["frequency"] != "instant"
                   for r in concepts)
    (balance,) = _concepts(out, "assets", "2024-09-30", "instant")
    assert balance["value"] == 1000
    assert not _metrics(out, "2024-06-30", "semiannual")


def test_metric_rows_marks():
    rows = _ttm_rows_for((2023, 2024))
    summaries = _summaries(rows)
    out = fundamentals_rows(rows, summaries)
    assert [r["kind"] for r in out] == sorted((r["kind"] for r in out),
                                              key=lambda k: k != KIND_CONCEPT)
    q2 = _period(summaries, "2024-06-30", "quarterly")
    point = {r["key"]: r for r in _metrics(out, "2024-06-30", "quarterly") if not r["ttm"]}
    on_derived = metrics_from_derived(q2)
    assert on_derived
    assert {k for k, r in point.items() if r["derived"] == DERIVED_INPUT} == on_derived
    assert all(r["derived"] is None for k, r in point.items() if k not in on_derived)
    ttm = {r["key"]: r for r in _metrics(out, "2024-06-30", "quarterly") if r["ttm"]}
    assert {"fcf_margin_ttm", "net_margin_ttm"} <= q2.ttm_from_derived
    assert all(ttm[k]["derived"] == DERIVED_INPUT and ttm[k]["ttm"] is True
               for k in q2.ttm_from_derived)
    m = ttm["net_margin_ttm"]
    assert set(m) == {"kind", "entity_scheme", "entity_value", "period_end", "frequency", "key",
                      "label", "value", "unit", "ttm", "sector_relevant", "derived"}
    assert (m["entity_scheme"], m["entity_value"]) == ("sec_cik", "0001652044")
    assert m["value"] == q2.ttm["net_margin_ttm"]["value"]
    annual = _metrics(out, "2024-12-31", "annual")
    assert annual and all(r["derived"] is None for r in annual)
    # derived block before ttm block, values only
    flags = [r["ttm"] for r in _metrics(out, "2024-06-30", "quarterly")]
    assert flags == sorted(flags)
    assert all(r["value"] is not None for r in out if r["kind"] == KIND_METRIC)


def test_metric_frequency_is_the_store_label():
    rows = _ttm_rows_for((2024,), quarters=(), ytd=("6M",))  # a semiannual reporter
    out = fundamentals_rows(rows, _summaries(rows))
    assert _metrics(out, "2024-06-30", "semiannual")
    assert not any(r["frequency"] == "semi-annual" for r in out)


def test_view_accepts_summaries_without_marks():
    rows = _ttm_rows_for((2023, 2024))
    real = _period(_summaries(rows), "2024-06-30", "quarterly")
    assert real.ttm_from_derived
    copy = SimpleNamespace(**{f.name: getattr(real, f.name) for f in fields(real)
                              if f.name != "ttm_from_derived"},
                           derived=real.derived, is_financial=real.is_financial)
    out = fundamentals_rows(rows, [copy])
    ttm = [r for r in out if r["kind"] == KIND_METRIC and r["ttm"]]
    assert ttm and all(r["derived"] is None for r in ttm)


def test_view_empty_and_one_sided_inputs():
    assert fundamentals_rows([], []) == []
    rows = _ttm_rows_for((2024,))
    alone = fundamentals_rows(rows, [])
    assert alone and all(r["kind"] == KIND_CONCEPT for r in alone)
    assert all(r["period_published"] is None and r["period_accession"] is None for r in alone)
    metrics = fundamentals_rows([], _summaries(rows))
    assert metrics and all(r["kind"] == KIND_METRIC for r in metrics)
    assert all(r["entity_scheme"] is None and r["entity_value"] is None for r in metrics)


def test_view_does_not_mutate_its_input():
    rows = _ttm_rows_for((2024,))
    before = [dict(r) for r in rows]
    fundamentals_rows(rows, _summaries(rows))
    assert rows == before


def test_view_is_deterministic():
    rows = _ttm_rows_for((2023, 2024)) + [_instant("assets", "2024-12-31", "2025-02-05", "FY")]
    summaries = _summaries(rows)
    assert fundamentals_rows(rows, summaries) == fundamentals_rows(list(rows), summaries)
