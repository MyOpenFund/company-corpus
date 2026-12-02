from __future__ import annotations

from datetime import date

import pytest

from company_corpus.financials import (
    Q4_RULES,
    _attach_ttm,
    FlowSeries,
    _build_flow_series,
    _standalone_quarter,
    _ttm_flow,
    flatten_points,
)


def _dur(start, end, val, filed, fp, form):
    return {"start": start, "end": end, "val": val, "accn": "a",
            "fy": 2025, "fp": fp, "form": form, "filed": filed}


# Apple net income: 3-month standalone quarters + the FY25 annual + the 9-month
# YTD ending 2025-06-28 (so the unreported FY-end quarter can be derived).
NI_FACTS = {"facts": {"us-gaap": {"NetIncomeLoss": {"label": "NI", "units": {"USD": [
    _dur("2024-09-29", "2024-12-28", 36330000000, "2025-01-30", "Q1", "10-Q"),
    _dur("2024-12-29", "2025-03-29", 24780000000, "2025-05-01", "Q2", "10-Q"),
    _dur("2025-03-30", "2025-06-28", 23434000000, "2025-08-01", "Q3", "10-Q"),
    _dur("2024-09-29", "2025-06-28", 84544000000, "2025-08-01", "Q3", "10-Q"),  # 9M YTD
    _dur("2024-09-29", "2025-09-27", 112010000000, "2025-11-01", "FY", "10-K"),  # FY25
    _dur("2025-09-28", "2025-12-27", 42097000000, "2026-01-29", "Q1", "10-Q"),
    _dur("2025-12-28", "2026-03-28", 29578000000, "2026-05-01", "Q2", "10-Q"),
]}}}}}


def test_build_flow_series_buckets_durations():
    s = _build_flow_series(flatten_points(NI_FACTS), "USD")
    assert s.quarterly["net_income"][date(2025, 12, 27)] == 42097000000
    assert s.annual["net_income"][date(2025, 9, 27)] == 112010000000
    assert s.ytd9["net_income"][date(2025, 6, 28)] == 84544000000


def test_standalone_quarter_derives_unreported_q4():
    s = _build_flow_series(flatten_points(NI_FACTS), "USD")
    # Direct 3-month quarter.
    assert _standalone_quarter(s, "net_income", date(2025, 12, 27)) == 42097000000
    # Fiscal year-end quarter is not reported standalone -> FY - 9M YTD.
    assert _standalone_quarter(s, "net_income", date(2025, 9, 27)) == 112010000000 - 84544000000


def test_ttm_flow_sums_trailing_four_quarters():
    s = _build_flow_series(flatten_points(NI_FACTS), "USD")
    # TTM net income to 2025-12-27 = Q(Dec25)+Q(Sep25 derived)+Q(Jun25)+Q(Mar25)
    ttm = _ttm_flow(s, "net_income", date(2025, 12, 27), "quarterly")
    assert ttm == 42097000000 + (112010000000 - 84544000000) + 23434000000 + 24780000000
    assert ttm == 117777000000


def test_ttm_flow_annual_uses_fy_value():
    s = _build_flow_series(flatten_points(NI_FACTS), "USD")
    assert _ttm_flow(s, "net_income", date(2025, 9, 27), "annual") == 112010000000


def test_compute_ttm_derived_roa_uses_average_assets():
    from company_corpus.financials import compute_ttm_derived
    # AAPL @ 2025-12-27: TTM NI 117,777M; avg assets (379,297 + 344,085)/2.
    d = compute_ttm_derived(
        t12={"net_income": 117777e6, "revenue": 400000e6},
        avg_assets=(379297e6 + 344085e6) / 2,
        avg_equity=None, pit_net_debt=None,
    )
    assert d["roa_ttm"]["value"] == pytest.approx(32.5629, abs=1e-3)
    assert d["roa_ttm"]["unit"] == "%"


def test_compute_ttm_derived_flags_financials_not_dropped():
    from company_corpus.financials import compute_ttm_derived
    d = compute_ttm_derived(
        t12={"revenue": 100e6, "operating_income": 20e6, "dep_amort": 5e6,
             "interest_expense": 2e6, "gross_profit": 40e6},
        avg_assets=400e6, avg_equity=200e6, pit_net_debt=10e6, is_financial=True,
    )
    for k in ("ebitda_margin_ttm", "interest_coverage_ttm", "asset_turnover_ttm",
              "gross_margin_ttm", "net_debt_to_ebitda_ttm"):
        assert k in d and d[k]["sector_relevant"] is False
    assert d["operating_margin_ttm"]["value"] == pytest.approx(20.0)
    assert d["operating_margin_ttm"]["sector_relevant"] is True


def test_compute_ttm_derived_omits_metrics_with_missing_inputs():
    from company_corpus.financials import compute_ttm_derived
    d = compute_ttm_derived(t12={"revenue": None, "net_income": 10e6},
                            avg_assets=None, avg_equity=None, pit_net_debt=None)
    assert "net_margin_ttm" not in d   # revenue missing
    assert "roa_ttm" not in d          # avg_assets missing


def _instant(end, val, filed):
    return {"end": end, "val": val, "accn": "a", "fy": 2025, "fp": "Q",
            "form": "10-Q", "filed": filed}


AAPL_TTM_FACTS = {"facts": {"us-gaap": {
    "NetIncomeLoss": {"label": "NI", "units": {"USD": [
        _dur("2023-10-01", "2023-12-30", 33916000000, "2024-02-02", "Q1", "10-Q"),
        _dur("2024-09-29", "2024-12-28", 36330000000, "2025-01-30", "Q1", "10-Q"),
        _dur("2024-12-29", "2025-03-29", 24780000000, "2025-05-01", "Q2", "10-Q"),
        _dur("2025-03-30", "2025-06-28", 23434000000, "2025-08-01", "Q3", "10-Q"),
        _dur("2024-09-29", "2025-06-28", 84544000000, "2025-08-01", "Q3", "10-Q"),
        _dur("2024-09-29", "2025-09-27", 112010000000, "2025-11-01", "FY", "10-K"),
        _dur("2025-09-28", "2025-12-27", 42097000000, "2026-01-29", "Q1", "10-Q"),
        _dur("2025-12-28", "2026-03-28", 29578000000, "2026-05-01", "Q2", "10-Q"),
    ]}},
    "Assets": {"label": "Assets", "units": {"USD": [
        _instant("2024-12-28", 344085000000, "2025-01-30"),
        _instant("2025-03-29", 331233000000, "2025-05-01"),
        _instant("2025-06-28", 331495000000, "2025-08-01"),
        _instant("2025-09-27", 359241000000, "2025-11-01"),
        _instant("2025-12-27", 379297000000, "2026-01-29"),
        _instant("2026-03-28", 371082000000, "2026-05-01"),
    ]}},
}}}


def _aapl_summary(end):
    from company_corpus.financials import attach_ttm_metrics, build_period_summaries
    summaries = build_period_summaries(AAPL_TTM_FACTS, company="Apple", company_current="Apple")
    attach_ttm_metrics(AAPL_TTM_FACTS, summaries)
    return next(s for s in summaries if s.period_end == end)


def test_attach_ttm_reproduces_bloomberg_aapl_roa():
    # Bloomberg-published quarterly ROA, reproduced to 4 dp by TTM NI / avg assets.
    dec = _aapl_summary(date(2025, 12, 27))
    assert dec.ttm["roa_ttm"]["value"] == pytest.approx(32.5629, abs=1e-3)
    mar = _aapl_summary(date(2026, 3, 28))
    assert mar.ttm["roa_ttm"]["value"] == pytest.approx(34.9060, abs=1e-3)


def test_attach_ttm_suppressed_when_year_ago_balance_missing():
    # The earliest quarter has no year-ago assets -> averaged metric omitted.
    early = _aapl_summary(date(2025, 3, 29))
    assert "roa_ttm" not in early.ttm


def test_normalized_rows_include_ttm_rows():
    from company_corpus.financials import normalized_rows
    dec = _aapl_summary(date(2025, 12, 27))
    rows = normalized_rows("0000320193", dec)
    roa = next(r for r in rows if r["concept"] == "roa_ttm")
    assert roa["kind"] == "derived_ttm"
    assert roa["value"] == pytest.approx(32.5629, abs=1e-3)


def test_flow_series_unions_fallback_tags():
    # Revenue split across vintages: 3-month + 9M YTD under the modern tag, but the
    # FISCAL-YEAR value under the older `Revenues` tag. The single-tag lookup would
    # miss the annual value, so the FY-end quarter (FY - 9M) could not be derived.
    facts = {"facts": {"us-gaap": {
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"label": "Rev", "units": {"USD": [
            _dur("2024-09-29", "2024-12-28", 100, "2025-01-30", "Q1", "10-Q"),
            _dur("2024-12-29", "2025-03-29", 110, "2025-05-01", "Q2", "10-Q"),
            _dur("2025-03-30", "2025-06-28", 120, "2025-08-01", "Q3", "10-Q"),
            _dur("2024-09-29", "2025-06-28", 330, "2025-08-01", "Q3", "10-Q"),  # 9M YTD
        ]}},
        "Revenues": {"label": "Rev", "units": {"USD": [
            _dur("2024-09-29", "2025-09-27", 450, "2025-11-01", "FY", "10-K"),   # FY only on the old tag
        ]}},
    }}}
    s = _build_flow_series(flatten_points(facts), "USD")
    # The FY value is picked up from the fallback `Revenues` tag despite the
    # higher-priority tag carrying the quarters.
    assert s.annual["revenue"][date(2025, 9, 27)] == 450
    # The FY-end quarter is now derivable: 450 (FY) - 330 (9M YTD) = 120.
    assert _standalone_quarter(s, "revenue", date(2025, 9, 27)) == 120


def _series(ytd9=None):
    q = {"revenue": {date(2024, 3, 31): 10.0, date(2024, 6, 30): 11.0, date(2024, 9, 30): 12.0,
                     date(2025, 3, 31): 14.0}}
    a = {"revenue": {date(2024, 12, 31): 46.0}}
    return FlowSeries(quarterly=q, annual=a, ytd9=ytd9 or {})


def test_sum_of_quarters_derives_q4_without_ytd9():
    s = _series()
    assert _standalone_quarter(s, "revenue", date(2024, 12, 31), q4_rule="sum_of_quarters") == 13.0
    assert _standalone_quarter(s, "revenue", date(2024, 12, 31)) is None  # ytd9 rule, no ytd9


def test_sum_of_quarters_needs_three_contiguous_quarters():
    s = _series()
    del s.quarterly["revenue"][date(2024, 6, 30)]
    assert _standalone_quarter(s, "revenue", date(2024, 12, 31), q4_rule="sum_of_quarters") is None


def test_ttm_flow_uses_the_rule():
    s = _series()
    assert _ttm_flow(s, "revenue", date(2025, 3, 31), "quarterly", q4_rule="sum_of_quarters") == 50.0
    assert _ttm_flow(s, "revenue", date(2025, 3, 31), "quarterly") is None


def test_unknown_rule_is_refused():
    with pytest.raises(ValueError, match="q4_rule"):
        _standalone_quarter(_series(), "revenue", date(2024, 12, 31), q4_rule="guess")
    assert Q4_RULES == ("ytd9", "sum_of_quarters")


def test_unknown_rule_refused_even_when_not_needed():
    with pytest.raises(ValueError, match="q4_rule"):
        _ttm_flow(_series(), "revenue", date(2024, 12, 31), "annual", q4_rule="guess")
    with pytest.raises(ValueError, match="q4_rule"):
        _attach_ttm(_series(), [], ttm_keys=("revenue",), q4_rule="typo")


def _fy_series(ends):
    return FlowSeries(quarterly={"revenue": {e: 10.0 for e in ends}},
                      annual={"revenue": {date(2024, 12, 31): 46.0}}, ytd9={})


def test_sum_of_quarters_gap_between_quarters_is_none():
    s = _fy_series([date(2024, 3, 31), date(2024, 5, 31), date(2024, 9, 30)])
    assert _standalone_quarter(s, "revenue", date(2024, 12, 31), q4_rule="sum_of_quarters") is None


def test_sum_of_quarters_last_quarter_not_adjacent_is_none():
    s = _fy_series([date(2024, 3, 15), date(2024, 6, 15), date(2024, 9, 15)])
    assert _standalone_quarter(s, "revenue", date(2024, 12, 31), q4_rule="sum_of_quarters") is None


def _margin_series(q2_income):
    ends = (date(2024, 3, 31), date(2024, 6, 30), date(2024, 9, 30), date(2024, 12, 31))
    income = dict(zip(ends, (1.0, q2_income, 3.0, 4.0)))
    return FlowSeries(quarterly={"revenue": {e: 100.0 for e in ends}, "net_income": income},
                      annual={}, ytd9={})


def _q4_summary():
    from company_corpus.financials import PeriodSummary

    return PeriodSummary(period_end=date(2024, 12, 31), frequency="quarterly",
                         publication_date=date(2025, 2, 1), sec_form="10-Q", accession="a",
                         company="X", company_current="X")


def test_attach_ttm_marks_a_value_that_moves_without_derived_quarters():
    """Spec 13 R3: a TTM metric present both ways but with another value is marked too."""
    s = _q4_summary()
    _attach_ttm(_margin_series(2.0), [s], ttm_keys=("revenue", "net_income"),
                filed_series=_margin_series(5.0))
    assert s.ttm["net_margin_ttm"]["value"] == pytest.approx(2.5)
    assert s.ttm_from_derived == {"net_margin_ttm"}
    same = _q4_summary()
    _attach_ttm(_margin_series(2.0), [same], ttm_keys=("revenue", "net_income"),
                filed_series=_margin_series(2.0))
    assert same.ttm and same.ttm_from_derived == frozenset()


def test_attach_ttm_without_filed_series_leaves_marks_empty():
    s = _q4_summary()
    _attach_ttm(_margin_series(2.0), [s], ttm_keys=("revenue", "net_income"))
    assert s.ttm and s.ttm_from_derived == frozenset()


def test_attach_ttm_from_flat_leaves_marks_empty():
    from company_corpus.financials import (CONCEPTS_BY_KEY, attach_ttm_from_flat,
                                           build_period_summaries)

    summaries = build_period_summaries(AAPL_TTM_FACTS, company="Apple", company_current="Apple")
    attach_ttm_from_flat(flatten_points(AAPL_TTM_FACTS), summaries,
                         concepts_by_key=CONCEPTS_BY_KEY)
    assert any(s.ttm for s in summaries)
    assert all(s.ttm_from_derived == frozenset() for s in summaries)


def _fy_9m(ytd9, ytd9_start, fy_start=date(2020, 1, 1)):
    end = date(2020, 12, 31)
    return FlowSeries(
        quarterly={}, annual={"revenue": {end: 400.0}}, ytd9={"revenue": ytd9},
        annual_start={"revenue": {end: fy_start}} if fy_start else {},
        ytd9_start={"revenue": ytd9_start} if ytd9_start else {})


def test_fy_minus_9m_uses_the_9m_sharing_the_fiscal_year_start():
    s = _fy_9m({date(2020, 9, 30): 300.0, date(2020, 9, 27): 290.0},
               {date(2020, 9, 30): date(2020, 1, 1), date(2020, 9, 27): date(2019, 12, 29)})
    assert _standalone_quarter(s, "revenue", date(2020, 12, 31)) == 100.0


def test_fy_minus_9m_never_takes_the_latest_by_default():
    s = _fy_9m({date(2020, 9, 30): 290.0, date(2020, 9, 27): 300.0},
               {date(2020, 9, 30): date(2019, 12, 29), date(2020, 9, 27): date(2020, 1, 1)})
    assert _standalone_quarter(s, "revenue", date(2020, 12, 31)) == 100.0


def test_no_9m_sharing_the_start_among_several_gives_none():
    s = _fy_9m({date(2020, 9, 30): 290.0, date(2020, 9, 27): 295.0},
               {date(2020, 9, 30): date(2019, 12, 29), date(2020, 9, 27): date(2019, 12, 30)})
    assert _standalone_quarter(s, "revenue", date(2020, 12, 31)) is None


def test_lone_9m_with_a_start_a_few_days_off_still_gives_q4():
    """ConAgra (52/53-week): FY starts 2011-05-30, its only 9M starts 2011-05-28."""
    end = date(2012, 5, 27)
    s = FlowSeries(quarterly={}, annual={"revenue": {end: 400.0}},
                   ytd9={"revenue": {date(2012, 2, 26): 300.0}},
                   annual_start={"revenue": {end: date(2011, 5, 30)}},
                   ytd9_start={"revenue": {date(2012, 2, 26): date(2011, 5, 28)}})
    assert _standalone_quarter(s, "revenue", end) == 100.0


def test_without_starts_a_single_9m_still_works_several_give_none():
    one = _fy_9m({date(2020, 9, 30): 300.0}, None, fy_start=None)
    assert _standalone_quarter(one, "revenue", date(2020, 12, 31)) == 100.0
    two = _fy_9m({date(2020, 9, 30): 301.0, date(2020, 9, 27): 289.0}, None, fy_start=None)
    assert _standalone_quarter(two, "revenue", date(2020, 12, 31)) is None


# --- Chantier 14 §5.3: an ambiguous quarter blocks TTM, and the TTM it would give is a gap ----

def test_ambiguous_quarter_blocks_the_fy_minus_9m_fallback():
    """Deckers ``dep_amort`` 2013-12-31: its two candidates disagree. FY - 9M (the one 9M sharing
    the fiscal year's start) would still give a value: the block takes it away."""
    end, q3 = date(2013, 12, 31), date(2013, 9, 30)
    s = FlowSeries(quarterly={}, annual={"dep_amort": {end: 60.0}}, ytd9={"dep_amort": {q3: 46.0}},
                   annual_start={"dep_amort": {end: date(2013, 1, 1)}},
                   ytd9_start={"dep_amort": {q3: date(2013, 1, 1)}})
    key = ("dep_amort", end)
    assert _standalone_quarter(s, "dep_amort", end) == 14.0
    assert _standalone_quarter(s, "dep_amort", end, blocked={key}) is None
    assert _standalone_quarter(s, "dep_amort", end, "sum_of_quarters", blocked={key}) is None
    direct = FlowSeries(quarterly={"dep_amort": {end: 14.0}}, annual={}, ytd9={})
    assert _standalone_quarter(direct, "dep_amort", end, blocked={key}) is None


_Q_ENDS = (date(2024, 3, 31), date(2024, 6, 30), date(2024, 9, 30), date(2024, 12, 31))


def _ambiguous_q4_series(*, net_income_q2=True):
    """Revenue and net income filed for Q1-Q3 2024; their Q4 comes from FY - 9M. The revenue Q4
    is ambiguous: FY - 9M alone would give 100."""
    q4 = _Q_ENDS[-1]
    income = {e: 10.0 for e in _Q_ENDS[:3]}
    if not net_income_q2:
        del income[_Q_ENDS[1]]
    start = date(2024, 1, 1)
    return FlowSeries(
        quarterly={"revenue": {e: 100.0 for e in _Q_ENDS[:3]}, "net_income": income},
        annual={"revenue": {q4: 400.0}, "net_income": {q4: 40.0}},
        ytd9={"revenue": {_Q_ENDS[2]: 300.0}, "net_income": {_Q_ENDS[2]: 30.0}},
        annual_start={"revenue": {q4: start}, "net_income": {q4: start}},
        ytd9_start={"revenue": {_Q_ENDS[2]: start}, "net_income": {_Q_ENDS[2]: start}})


def _q4_2024_summary(frequency="quarterly"):
    from company_corpus.financials import PeriodSummary

    return PeriodSummary(period_end=_Q_ENDS[-1], frequency=frequency,
                         publication_date=date(2025, 2, 1), sec_form="10-K", accession="a",
                         company="X", company_current="X")


def test_ttm_needing_an_ambiguous_quarter_is_a_gap():
    s = _q4_2024_summary()
    key = ("revenue", _Q_ENDS[-1])
    _attach_ttm(_ambiguous_q4_series(), [s], ttm_keys=("revenue", "net_income"),
                ambiguous={key: (100.0, 120.0)})
    assert "net_margin_ttm" not in s.ttm
    assert s.ttm_ambiguous == {"net_margin_ttm": (key,)}
    assert s.ttm_from_derived == frozenset()
    plain = _q4_2024_summary()
    _attach_ttm(_ambiguous_q4_series(), [plain], ttm_keys=("revenue", "net_income"))
    assert plain.ttm["net_margin_ttm"]["value"] == pytest.approx(10.0)
    assert plain.ttm_ambiguous == {}


def test_annual_ttm_is_never_marked():
    s = _q4_2024_summary("annual")
    key = ("revenue", _Q_ENDS[-1])
    _attach_ttm(_ambiguous_q4_series(), [s], ttm_keys=("revenue", "net_income"),
                ambiguous={key: (100.0, 120.0)})
    assert s.ttm["net_margin_ttm"]["value"] == pytest.approx(10.0)
    assert s.ttm_ambiguous == {}


def test_ttm_missing_another_quarter_stays_absent_not_a_gap():
    """Review Focus 3: net income Q2 is missing too, so no candidate would give a value."""
    s = _q4_2024_summary()
    _attach_ttm(_ambiguous_q4_series(net_income_q2=False), [s],
                ttm_keys=("revenue", "net_income"),
                ambiguous={("revenue", _Q_ENDS[-1]): (100.0, 120.0)})
    assert "net_margin_ttm" not in s.ttm
    assert s.ttm_ambiguous == {}


def test_combinations_past_the_bound_mark_a_gap(monkeypatch):
    import company_corpus.financials as financials

    series = _ambiguous_q4_series()
    del series.quarterly["net_income"][_Q_ENDS[1]]
    del series.quarterly["revenue"][_Q_ENDS[0]]  # missing too: no combination gives a value
    amb = {("revenue", _Q_ENDS[-1]): (100.0, 120.0), ("net_income", _Q_ENDS[1]): (9.0, 11.0)}
    tried = _q4_2024_summary()
    _attach_ttm(series, [tried], ttm_keys=("revenue", "net_income"), ambiguous=amb)
    assert "net_margin_ttm" not in tried.ttm and tried.ttm_ambiguous == {}
    # 2 x 2 = 4 combinations > 1: a gap, conservatively, without trying
    monkeypatch.setattr(financials, "MAX_COMBINATIONS", 1)
    s = _q4_2024_summary()
    _attach_ttm(series, [s], ttm_keys=("revenue", "net_income"), ambiguous=amb)
    assert "net_margin_ttm" not in s.ttm
    assert s.ttm_ambiguous == {"net_margin_ttm": (("net_income", _Q_ENDS[1]),
                                                  ("revenue", _Q_ENDS[-1]))}


def test_two_ambiguous_quarters_within_the_bound_are_tried_together():
    from company_corpus.financials import MAX_COMBINATIONS

    assert MAX_COMBINATIONS == 64
    s = _q4_2024_summary()
    series = _ambiguous_q4_series()
    del series.quarterly["net_income"][_Q_ENDS[1]]
    amb = {("revenue", _Q_ENDS[-1]): (100.0, 120.0), ("net_income", _Q_ENDS[1]): (9.0, 11.0)}
    _attach_ttm(series, [s], ttm_keys=("revenue", "net_income"), ambiguous=amb)
    assert "net_margin_ttm" not in s.ttm
    assert s.ttm_ambiguous == {"net_margin_ttm": (("net_income", _Q_ENDS[1]),
                                                  ("revenue", _Q_ENDS[-1]))}


def test_sum_of_quarters_marks_an_ambiguous_quarter_a_window_q4_rests_on():
    """Under ``sum_of_quarters`` the window's Q4 2023 is FY 2023 minus Q1-Q3 2023: an ambiguous
    Q2 2023, outside the window, is what the TTM at Q3 2024 needs. Filed net income everywhere."""
    from company_corpus.financials import PeriodSummary

    y23 = (date(2023, 3, 31), date(2023, 6, 30), date(2023, 9, 30))
    q4, y24 = date(2023, 12, 31), _Q_ENDS[:3]
    revenue = {e: 100.0 for e in (y23[0], y23[2], *y24)}
    series = FlowSeries(
        quarterly={"revenue": revenue, "net_income": {e: 10.0 for e in (*y23, q4, *y24)}},
        annual={"revenue": {q4: 400.0}}, ytd9={})
    key = ("revenue", y23[1])
    s = PeriodSummary(period_end=y24[-1], frequency="quarterly", publication_date=None,
                      sec_form="10-Q", accession="a", company="X", company_current="X")
    _attach_ttm(series, [s], ttm_keys=("revenue", "net_income"), q4_rule="sum_of_quarters",
                ambiguous={key: (100.0, 120.0)})
    assert "net_margin_ttm" not in s.ttm
    assert s.ttm_ambiguous == {"net_margin_ttm": (key,)}


# --- R2: several 9M, none sharing the FY start: agreeing Q4s give a value ----------------------

def test_several_9m_none_sharing_the_start_but_agreeing_give_q4():
    """Jacobs FY 2009-10-02: 9M ending 06-30 and 07-03 both start 2008-10-01 (FY start 09-27)
    and give the same Q4."""
    end = date(2009, 10, 2)
    a, b = date(2009, 6, 30), date(2009, 7, 3)
    s = FlowSeries(quarterly={}, annual={"revenue": {end: 400.0}},
                   ytd9={"revenue": {a: 300.0, b: 300.0}},
                   annual_start={"revenue": {end: date(2008, 9, 27)}},
                   ytd9_start={"revenue": {a: date(2008, 10, 1), b: date(2008, 10, 1)}})
    assert _standalone_quarter(s, "revenue", end) == 100.0


def test_several_9m_unknown_start_does_not_count_as_sharing():
    s = _fy_9m({date(2020, 9, 30): 289.0, date(2020, 9, 27): 301.0},
               {date(2020, 9, 27): date(2019, 12, 29)})
    assert _standalone_quarter(s, "revenue", date(2020, 12, 31)) is None


# --- R3: several 9M sharing the FY start: the agreement step over the shared set -------------

def test_two_equal_9m_both_sharing_the_fy_start_give_q4():
    s = _fy_9m({date(2020, 9, 30): 300.0, date(2020, 9, 27): 300.0},
               {date(2020, 9, 30): date(2020, 1, 1), date(2020, 9, 27): date(2020, 1, 1)})
    assert _standalone_quarter(s, "revenue", date(2020, 12, 31)) == 100.0


def test_two_disagreeing_9m_both_sharing_the_fy_start_give_none():
    s = _fy_9m({date(2020, 9, 30): 300.0, date(2020, 9, 27): 287.0},
               {date(2020, 9, 30): date(2020, 1, 1), date(2020, 9, 27): date(2020, 1, 1)})
    assert _standalone_quarter(s, "revenue", date(2020, 12, 31)) is None


def test_agreement_is_over_the_shared_9ms_only_when_several_share():
    """Two 9M share the FY start and agree; a third, starting elsewhere, disagrees: it is not
    one of the fiscal year's, so the shared two give Q4 (the earliest-ending one)."""
    a, b, c = date(2020, 9, 27), date(2020, 9, 30), date(2020, 10, 2)
    s = _fy_9m({a: 300.0, b: 300.0, c: 250.0},
               {a: date(2020, 1, 1), b: date(2020, 1, 1), c: date(2019, 12, 29)})
    assert _standalone_quarter(s, "revenue", date(2020, 12, 31)) == 100.0


def test_ttm_gap_mark_is_never_an_empty_tuple():
    """M4: when re-blocking any one ambiguous quarter keeps the value (here a ``ttm_from`` that
    needs only one of the two), none can be isolated and the mark holds them all."""
    from company_corpus.financials import _ttm_gaps

    s = _q4_2024_summary()
    series = _ambiguous_q4_series()
    pairs = (("revenue", _Q_ENDS[1]), ("revenue", _Q_ENDS[-1]))
    amb = {p: (100.0, 120.0) for p in pairs}

    def ttm_from(_trial, blocked):
        return {} if all(p in blocked for p in pairs) else {"net_margin_ttm": {"value": 1.0}}

    marks = _ttm_gaps(series, s, {}, ttm_from, amb, {"net_margin_ttm": frozenset({"revenue"})})
    assert marks == {"net_margin_ttm": pairs}


# --- Task 4 rulings: semi-annual summaries are marked too (T4-2); filed_series is blocked as well
# and the derived marks stay consistent with the gaps (T4-4) ---------------------------------

def test_semiannual_ttm_needing_an_ambiguous_quarter_is_a_gap():
    """T4-2: a semi-annual summary's TTM sums the same quarter window, so it is blocked and
    marked like a quarterly one; leaving it unmarked would make the value vanish silently."""
    s = _q4_2024_summary("semi-annual")
    key = ("revenue", _Q_ENDS[-1])
    plain = _q4_2024_summary("semi-annual")
    _attach_ttm(_ambiguous_q4_series(), [plain], ttm_keys=("revenue", "net_income"))
    assert plain.ttm["net_margin_ttm"]["value"] == pytest.approx(10.0)
    _attach_ttm(_ambiguous_q4_series(), [s], ttm_keys=("revenue", "net_income"),
                ambiguous={key: (100.0, 120.0)})
    assert "net_margin_ttm" not in s.ttm
    assert s.ttm_ambiguous == {"net_margin_ttm": (key,)}


def test_derived_marks_and_gaps_stay_consistent_with_a_filed_series():
    """T4-4: the net income Q4 is ambiguous (net margin TTM a gap) and the revenue Q2 derived
    (filed series without it): operating margin TTM is marked derived, the gap never is, even
    though the filed series files a net income Q4 the block must ignore."""
    import copy

    keys = ("revenue", "net_income", "operating_income")
    series = _ambiguous_q4_series()
    q4, start = _Q_ENDS[-1], date(2024, 1, 1)
    series.quarterly["operating_income"] = {e: 20.0 for e in _Q_ENDS[:3]}
    series.annual["operating_income"] = {q4: 80.0}
    series.ytd9["operating_income"] = {_Q_ENDS[2]: 60.0}
    series.annual_start["operating_income"] = {q4: start}
    series.ytd9_start["operating_income"] = {_Q_ENDS[2]: start}
    filed = copy.deepcopy(series)
    del filed.quarterly["revenue"][_Q_ENDS[1]]
    filed.quarterly["net_income"][q4] = 10.0
    key = ("net_income", q4)
    s = _q4_2024_summary()
    _attach_ttm(series, [s], ttm_keys=keys, filed_series=filed, ambiguous={key: (10.0, 12.0)})
    assert s.ttm["operating_margin_ttm"]["value"] == pytest.approx(20.0)
    assert s.ttm_from_derived == {"operating_margin_ttm"}
    assert s.ttm_ambiguous == {"net_margin_ttm": (key,)}
    assert not s.ttm_from_derived & set(s.ttm_ambiguous)
    assert s.ttm_from_derived <= set(s.ttm)
