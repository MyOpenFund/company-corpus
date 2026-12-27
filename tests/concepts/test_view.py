"""The public fundamentals view (spec 13 R4, R5): concept rows with their period's publication,
then metric rows with their derived-input marks."""
from __future__ import annotations

from dataclasses import fields
from datetime import date
from types import SimpleNamespace

import copy

import pytest

from company_corpus.concepts.quarters import FORMULA_Q4, metrics_from_derived
from company_corpus.concepts.store_summaries import summaries_from_rows
from company_corpus.concepts.view import (AMBIGUOUS, AMBIGUOUS_INPUT, DERIVED_INPUT,
                                          KIND_CONCEPT, KIND_METRIC, fundamentals_rows)
from company_corpus.financials import PeriodSummary

from .test_derived_quarters import _ttm_rows_for, row
from .test_store_summaries import _ambiguous_q4_rows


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
                      "label", "value", "unit", "ttm", "sector_relevant", "derived", "broad_definition"}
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


@pytest.mark.parametrize("make", [lambda: _ttm_rows_for((2024,)), _ambiguous_q4_rows])
def test_view_does_not_mutate_its_input(make):
    rows = make()
    summaries = _summaries(rows)
    before, before_s = copy.deepcopy(rows), copy.deepcopy(summaries)
    fundamentals_rows(rows, summaries)
    assert rows == before
    assert summaries == before_s


@pytest.mark.parametrize("make", [
    lambda: _ttm_rows_for((2023, 2024)) + [_instant("assets", "2024-12-31", "2025-02-05", "FY")],
    _ambiguous_q4_rows])
def test_view_is_deterministic(make):
    rows = make()
    summaries = _summaries(rows)
    first = fundamentals_rows(rows, summaries)
    assert first == fundamentals_rows(list(rows), summaries)
    # the gap rows do not depend on the input row order either
    gaps = [r for r in first if r["derived"] in (AMBIGUOUS, AMBIGUOUS_INPUT)]
    assert gaps == [r for r in fundamentals_rows(rows[::-1], summaries)
                    if r["derived"] in (AMBIGUOUS, AMBIGUOUS_INPUT)]


# --- spec 14 §5.4: ambiguous quarters as explained gap rows -----------------------------------

_Q4 = date(2024, 12, 31)


def _gap(out):
    return [r for r in out if r["kind"] == KIND_CONCEPT and r["derived"] == AMBIGUOUS]


def test_concept_gap_row_in_place_with_candidates():
    rows = _ambiguous_q4_rows()
    summaries = _summaries(rows)
    out = fundamentals_rows(rows, summaries)
    (gap,) = _gap(out)
    s = _period(summaries, "2024-12-31", "quarterly")
    assert AMBIGUOUS == "ambiguous"
    assert (gap["concept"], gap["valid_date"], gap["frequency"]) == ("revenue", _Q4, "quarterly")
    assert gap["value"] is None and gap["period_start"] is None
    assert gap["kind"] == KIND_CONCEPT and gap["derived"] == "ambiguous"
    assert gap["location"] == "derived" and gap["original_tag"] is None
    assert len(gap["candidates"]) == 2
    assert [c["value"] for c in gap["candidates"]] == [250, 206]
    assert gap["conflict"] is False and gap["on_statement"] is True
    assert gap["broad_definition"] is False
    assert (gap["entity_scheme"], gap["entity_value"], gap["basis"], gap["source_code"],
            gap["unit"]) == ("cik", "1", "consolidated", "sec", "USD")
    assert gap["known_at"] is not None and gap["filing_ref"] is not None
    assert (gap["period_published"], gap["period_accession"]) == (s.publication_date,
                                                                  s.accession or None)
    assert gap["period_published"] is not None
    # with_quarters order: the derived tail sorted by (concept, valid_date), the gap in place
    concepts = [r for r in out if r["kind"] == KIND_CONCEPT]
    tail = [(r["concept"], r["valid_date"]) for r in concepts if r["derived"] is not None]
    assert tail == [("net_income", date(2023, 12, 31)), ("net_income", _Q4),
                    ("revenue", date(2023, 12, 31)), ("revenue", _Q4)]
    assert concepts[-1] is gap


def test_metric_gap_rows_point_to_the_ambiguous_quarter():
    rows = _ambiguous_q4_rows()
    summaries = _summaries(rows)
    s = _period(summaries, "2024-12-31", "quarterly")
    out = fundamentals_rows(rows, summaries)
    gaps = {(r["key"], r["ttm"]): r for r in _metrics(out, "2024-12-31", "quarterly")
            if r["derived"] == AMBIGUOUS_INPUT}
    assert AMBIGUOUS_INPUT == "ambiguous input"
    assert set(gaps) >= {("net_margin", False), ("net_margin_ttm", True)}
    pointer = [{"concept": "revenue", "period_end": _Q4}]
    for (key, is_ttm), g in gaps.items():
        assert g["value"] is None and "candidates" not in g
        assert g["ambiguous_inputs"] == pointer
        assert set(g) == {"kind", "entity_scheme", "entity_value", "period_end", "frequency",
                          "key", "label", "value", "unit", "ttm", "sector_relevant", "derived",
                          "ambiguous_inputs", "broad_definition"}
        assert (g["entity_scheme"], g["entity_value"]) == ("cik", "1")
        block = s.ttm if is_ttm else s.derived
        assert key not in block or block[key].get("value") is None
    pit, ttm = gaps[("net_margin", False)], gaps[("net_margin_ttm", True)]
    assert (pit["label"], pit["unit"]) == ("Net margin", "%")
    assert (ttm["label"], ttm["unit"]) == ("Net margin (TTM)", "%")
    assert pit["sector_relevant"] is True and ttm["sector_relevant"] is True
    # metric rows with a value never also come as a gap, and carry no pointer
    valued = [r for r in out if r["kind"] == KIND_METRIC and r["value"] is not None]
    assert valued and all("ambiguous_inputs" not in r for r in valued)
    assert not {(r["period_end"], r["frequency"], r["key"], r["ttm"]) for r in valued} & {
        (g["period_end"], g["frequency"], g["key"], g["ttm"]) for g in gaps.values()}
    # every metric row without a value is a gap row
    assert all(r["derived"] == AMBIGUOUS_INPUT for r in out
               if r["kind"] == KIND_METRIC and r["value"] is None)
    # no gap at the other quarters
    assert not [r for r in out if r["kind"] == KIND_METRIC and r["value"] is None
                and r["period_end"] != _Q4]


def test_filed_and_derived_rows_have_no_candidates_key():
    rows = _ambiguous_q4_rows()
    out = fundamentals_rows(rows, _summaries(rows))
    others = [r for r in out if r["kind"] == KIND_CONCEPT and r["derived"] != AMBIGUOUS]
    assert any(r["derived"] is None for r in others)
    assert any(r["derived"] is not None for r in others)
    assert all("candidates" not in r for r in others)
    assert all("candidates" not in r for r in fundamentals_rows(*(lambda x: (x, _summaries(x)))(
        _ttm_rows_for((2023, 2024)))))


def test_ambiguous_quarter_at_a_6m_end_keeps_the_6m_visible():
    """Review Focus 4: a quarterly filer whose Q2 is ambiguous (two year-to-date chains of
    different starts, as a 52/53-week switch would give: 6M - Q1 = 150 and 110) keeps its 6M
    rows: an ambiguous quarter is no quarter for the hiding, the 6M fills a gap with a sure
    value (spec 14 §5.2)."""
    rows = [row("capex", "quarterly", "2024-01-01", "2024-03-31", 100, "2024-04-25", "Q1"),
            row("capex", "semiannual", "2024-01-01", "2024-06-30", 250, "2024-07-24", "Q2"),
            row("capex", "quarterly", "2024-01-02", "2024-03-31", 100, "2024-04-25", "Q1b"),
            row("capex", "semiannual", "2024-01-02", "2024-06-30", 210, "2024-07-24", "Q2b")]
    out = fundamentals_rows(rows, _summaries(rows))
    (gap,) = _gap(out)
    assert gap["valid_date"] == date(2024, 6, 30)
    assert sorted(c["value"] for c in gap["candidates"]) == [110, 150]
    assert len(_concepts(out, "capex", "2024-06-30", "semiannual")) == 2



def test_concept_gap_row_has_every_key_of_a_filed_row():
    """M3: a gap row carries every key a selection row has, ``review_status`` from the candidate
    that made the gap visible (FY - 9M, known with ``FY-old``) and ``dictionary_version`` from
    its inputs. Only ``candidates`` is its own; ``value`` and ``period_start`` are None."""
    from .test_derived_quarters import _fiscal_year_change

    rows = [{**r, "dictionary_version": "9.9", "broad_definition": False,
             "review_status": "pending" if r["filing_ref"] == "FY-old" else "reviewed"}
            for r in _fiscal_year_change(fy_value=59931, filed_q1=True)]
    out = fundamentals_rows(rows, _summaries(rows))
    (gap,) = _gap(out)
    filed = next(r for r in out if r["kind"] == KIND_CONCEPT and r["derived"] is None)
    assert set(gap) >= set(filed)
    assert set(gap) - set(filed) == {"candidates"}
    assert gap["filing_ref"] == "FY-old"
    assert (gap["review_status"], gap["dictionary_version"]) == ("pending", "9.9")

def test_view_rejects_rows_of_two_entities():
    rows = _ttm_rows_for((2024,))
    other = [{**r, "entity_value": "0000000002"} for r in rows]
    with pytest.raises(ValueError, match="one entity"):
        fundamentals_rows(rows + other, _summaries(rows))


def test_a_concept_gap_row_is_broad_when_any_candidate_input_is():
    """TASK-63: ``broad_definition`` of a gap row is the OR of its candidates' inputs."""
    rows = _ambiguous_q4_rows()
    for r in rows:
        if r["concept"] == "revenue" and r["frequency"] == "ytd9" and r["period_start"] == date(
                2024, 4, 1):
            r["broad_definition"] = True
    (gap,) = _gap(fundamentals_rows(rows, _summaries(rows)))
    assert gap["broad_definition"] is True
