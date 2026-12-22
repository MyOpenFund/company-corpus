from datetime import date

import pytest

from company_corpus.concepts.coverage import coverage, format_coverage, positioned_tags
from company_corpus.concepts.dictionary import load_dictionary
from company_corpus.financials import (FlowSeries, _standalone_quarter, attach_ttm_metrics, build_period_summaries,
                                       compute_derived)
from tests.concepts.support import fixture, selected


def _v(**kw):
    return {k: {"value": v, "unit": "USD", "label": k} for k, v in kw.items()}


@pytest.mark.parametrize("values, expected", [
    (dict(long_term_debt=100, lt_debt_current=10, short_term_debt=5), 115),
    (dict(long_term_debt=100, debt_current_total=30), 130),
    (dict(long_term_debt=100, debt_current_total=30, short_term_debt=5), 130),
    (dict(long_term_debt=100, lt_debt_current=10, short_term_debt=25, debt_current_total=30), 130),  # no double count
    (dict(long_term_debt=100, debt_current_total=3, short_term_debt=5), 105),
    (dict(long_term_debt=100, debt_total=999), 999),
    (dict(long_term_debt=100, lt_debt_current=10, debt_total=50), 110),
    (dict(long_term_debt=100, long_term_debt_lines=300, lt_debt_current=10), 310),
    (dict(long_term_debt=100, long_term_debt_lines=30, lt_debt_current=10), 110),
    (dict(long_term_debt_lines=30, lt_debt_current=10), 40),
    (dict(long_term_debt_incl_current=100, short_term_debt=5), 105),
    (dict(long_term_debt_incl_current=100, lt_debt_current=10), 100),
    (dict(long_term_debt_incl_current=100, lt_debt_current=10, debt_current_total=30), 120),
    (dict(long_term_debt_incl_current=100, debt_current_total=30), 100),    # its current part is unknown
    (dict(long_term_debt_incl_current=0, debt_total=75859), 75859),         # a stray zero loses
    (dict(long_term_debt=0), 0),
    (dict(long_term_debt=100, lt_debt_current=10, long_term_debt_incl_current=90, short_term_debt=5), 115),
    (dict(long_term_debt=947, short_term_debt=460, long_term_debt_incl_current=1410), 1410),  # the same debt, once
    (dict(long_term_debt=100, short_term_debt=20, long_term_debt_incl_current=150), 170),     # another figure: adds
    (dict(long_term_debt=900, lt_debt_current=47, short_term_debt=460, long_term_debt_incl_current=1410), 1410),
    (dict(long_term_debt=947, debt_current_total=460, long_term_debt_incl_current=1410), 1410),
    (dict(long_term_debt=947, short_term_debt=460, long_term_debt_incl_current=1435), 1435),  # at 2% still one figure
    (dict(long_term_debt=947, short_term_debt=460, long_term_debt_incl_current=1440), 1900),  # beyond it, two
    # The accepted cost: a gross total within 2% hides a real short-term line (the true total is 1085).
    (dict(long_term_debt=1000, lt_debt_current=50, short_term_debt=15, long_term_debt_incl_current=1070), 1070),
    (dict(debt_total=500, lt_debt_current=10), 500),
    (dict(debt_components=70, lt_debt_current=10), 70),         # the lines include current maturities
    (dict(debt_components=70, short_term_debt=5), 75),
    (dict(debt_components=70, long_term_debt=50), 50),
    (dict(debt_components=70, long_term_debt=0), 70),           # a stray zero is no noncurrent figure
    (dict(debt_total=500, debt_components=70), 500),
    (dict(short_term_debt=5), 5),
    (dict(lt_debt_current=10, short_term_debt=5), 15),
    (dict(debt_current_total=30), 30),
    (dict(debt_current_total=30, short_term_debt=5), 30),
])
def test_total_debt_order(values, expected):
    assert compute_derived(_v(**values), debt_rule="concepts")["total_debt"]["value"] == expected


def _lines(on_statement, **kw):
    return {k: {"value": v, "unit": "USD", "label": k, "on_statement": k in on_statement}
            for k, v in kw.items()}


@pytest.mark.parametrize("on_statement, values, expected", [
    # NXP: the balance sheet's total, the note's short-term figure left out
    ({"long_term_debt", "debt_current_total"},
     dict(long_term_debt=10972, debt_current_total=1250, short_term_debt=2000, lt_debt_current=1250), 12222),
    # Parker-Hannifin: one current line on the balance sheet, a note's parts repeat it
    ({"long_term_debt", "lt_debt_current"},
     dict(long_term_debt=6766, lt_debt_current=1754, short_term_debt=1000, debt_current_total=706), 8520),
    # Walmart: two current lines on the balance sheet add up, a narrower total does not win
    ({"long_term_debt", "lt_debt_current", "short_term_debt"},
     dict(long_term_debt=34624, lt_debt_current=3542, short_term_debt=6596, debt_total=38166), 44762),
    # PepsiCo: a whole with no known current part adds nothing to a total with current maturities
    ({"long_term_debt", "debt_current_total", "short_term_debt"},
     dict(long_term_debt=42321, debt_current_total=6861, short_term_debt=6861, long_term_debt_incl_current=46351), 49182),
    # Johnson & Johnson: the one balance sheet line holds the maturities a note gives
    ({"long_term_debt", "short_term_debt"},
     dict(long_term_debt=39438, short_term_debt=8495, lt_debt_current=2000, debt_current_total=8500,
          long_term_debt_incl_current=41438), 47933),
    # AMD: one line under a tag that changed between filings
    ({"long_term_debt", "lt_debt_current", "short_term_debt"},
     dict(long_term_debt=2348, lt_debt_current=874, short_term_debt=874), 3222),
    # A bank: both lines on the statement
    ({"long_term_debt_incl_current", "short_term_debt"},
     dict(long_term_debt_incl_current=435206, short_term_debt=64776), 499982),
])
def test_only_the_balance_sheets_current_lines_count(on_statement, values, expected):
    assert compute_derived(_lines(on_statement, **values), debt_rule="concepts")["total_debt"]["value"] == expected


@pytest.mark.parametrize("ytd", [
    {date(2016, 6, 24): 7156, date(2016, 6, 30): 14583},
    {date(2016, 6, 30): 14583, date(2016, 6, 24): 7156},
])
def test_the_fourth_quarter_takes_the_nine_months_sharing_the_fiscal_year_start_in_any_row_order(ytd):
    # Johnson Controls FY2016: Tyco's nine months to June 24 and the merged company's to June 30;
    # only the second starts with the fiscal year.
    fy_start = date(2015, 10, 1)
    series = FlowSeries(
        quarterly={}, annual={"revenue": {date(2016, 9, 30): 20837}}, ytd9={"revenue": ytd},
        annual_start={"revenue": {date(2016, 9, 30): fy_start}},
        ytd9_start={"revenue": {date(2016, 6, 24): date(2015, 9, 27), date(2016, 6, 30): fy_start}})
    assert _standalone_quarter(series, "revenue", date(2016, 9, 30)) == 20837 - 14583


def test_a_debt_free_filer_has_no_total_debt():
    assert "total_debt" not in compute_derived(_v(assets=10), debt_rule="concepts")


def test_the_default_rule_still_reads_tags_for_the_other_pillars():
    values = {"long_term_debt": {"value": 1000, "unit": "EUR", "label": "x", "tag": "Borrowings"},
              "short_term_debt": {"value": 300, "unit": "EUR", "label": "x", "tag": "CurrentBorrowings"}}
    assert compute_derived(values)["total_debt"]["value"] == 1000


def test_net_debt_uses_bundled_cash_when_cash_is_empty():
    d = compute_derived(_v(long_term_debt=100, cash_and_st_investments=30, short_term_investments=7),
                        debt_rule="concepts")
    assert d["net_debt"]["value"] == 70


def test_one_filing_one_concept_and_a_tag_only_as_comparative():
    def rev(val, start, end):
        return {"val": val, "start": start, "end": end, "accn": "A", "form": "10-K", "filed": "2025-02-01"}

    facts = {"facts": {"us-gaap": {"Revenues": {"units": {"USD": [
        rev(10, "2024-01-01", "2024-12-31"), rev(9, "2023-01-01", "2023-12-31")]}}}}}
    summaries = build_period_summaries(facts, company="X", company_current="X")
    attach_ttm_metrics(facts, summaries)
    assert [(s.fy, s.values["revenue"]["value"], s.values["revenue"]["location"]) for s in summaries] == [
        (2024, 10, "unknown"), (2023, 9, "unknown")]
    assert not summaries[0].derived.get("total_debt")


def test_marriott_total_debt_end_to_end():
    fx = fixture("marriott")
    (fy,) = [s for s in build_period_summaries(fx["facts"], company="M", company_current="M",
                                               statements=fx["statements"])
             if s.frequency == "annual" and s.period_end.isoformat() == "2025-12-31"]
    assert fy.values["long_term_debt"]["tag"] == "LongTermDebtAndCapitalLeaseObligations"
    assert fy.derived["total_debt"]["value"] == 16204000000


@pytest.mark.parametrize("name, end, total, cash, net_debt", [
    ("block", "2025-12-31", 7289018000, 6564092000, 724926000),      # note total beats a partial line
    ("eqt", "2025-12-31", 7800328000, None, None),                   # a partial line is not the total
    ("truist", "2025-12-31", 69802000000, None, None),               # short-term borrowings kept
    ("jpmorgan", "2025-12-31", 499982000000, None, None),            # total + short-term borrowings
    ("target", "2026-01-31", 16456000000, None, 10968000000),        # note Cash ignored, bundled used
    ("waters", "2025-12-31", 1410000000, None, None),                # LongTermDebt already holds short-term
    ("tmobile", "2025-12-31", 86282000000, None, None),              # same
])
def test_total_debt_on_real_filings(name, end, total, cash, net_debt):
    fx = fixture(name)
    (fy,) = [s for s in build_period_summaries(fx["facts"], company=name, company_current=name,
                                               statements=fx["statements"])
             if s.frequency == "annual" and s.period_end.isoformat() == end]
    assert fy.derived["total_debt"]["value"] == total
    if cash is not None:
        assert fy.values["cash"]["value"] == cash
    if name == "target":
        assert "cash" not in fy.values
    if net_debt is not None:
        assert fy.derived["net_debt"]["value"] == net_debt


def test_net_income_falls_back_to_the_common_line_on_the_income_statement():
    fx = fixture("caterpillar")
    (fy,) = [s for s in build_period_summaries(fx["facts"], company="C", company_current="C",
                                               statements=fx["statements"])
             if s.frequency == "annual" and s.period_end.isoformat() == "2025-12-31"]
    assert fy.values["net_income"]["tag"] == "NetIncomeLossAvailableToCommonStockholdersBasic"
    assert fy.values["net_income"]["value"] == 8884000000


def test_roe_of_an_issuer_reporting_only_the_line_to_common():
    """Truist's net income line is already after its preferred dividends (333 m in FY2025)."""
    fx = fixture("truist")
    roe = {s.period_end.isoformat(): s.derived["roe"]["value"]
           for s in build_period_summaries(fx["facts"], company="T", company_current="T",
                                           statements=fx["statements"])
           if s.frequency == "annual" and "roe" in s.derived}
    assert roe["2025-12-31"] == pytest.approx(4974 / 65189 * 100)   # 7.63 %, not 7.12 %
    assert roe["2024-12-31"] == pytest.approx(4469 / 63679 * 100)   # 7.02 %, not 6.47 %


def test_xbrl_reports_a_failed_statements_refresh_and_still_builds(config, xbrl_fetcher, monkeypatch):
    import company_corpus.pipeline as pipeline
    from company_corpus.opendata.statements import StatementsReport

    monkeypatch.setattr(pipeline, "refresh_statements", lambda *a, **kw: StatementsReport(
        write=True, errors=["2026q3: expected and missing (404)"]))
    rep = pipeline.fetch_financials(["320193"], config=config, fetcher=xbrl_fetcher, dry_run=False)
    assert rep.periods > 0 and rep.errors[0]["source"] == "sec_statements"


def _on_statement(name):
    return positioned_tags(((s["accn"], s["tag"], s["version"]) for s in fixture(name)["statements"]),
                           load_dictionary())


def test_a_chain_tag_on_the_statement_without_a_value_is_counted():
    c = coverage(selected("hershey"), _on_statement("hershey"))
    assert c["coverage:eps_basic:absent"] == 1 and c["coverage:eps_basic:on_statement_no_value"] == 1
    assert c["coverage:assets:statement"] == 1
    assert c["coverage:rnd_expense:on_statement_no_value"] == 0
    ford = coverage(selected("ford"), _on_statement("ford"))
    assert ford["coverage:long_term_debt:on_statement_no_value"] == 1


def test_no_annual_period_is_counted_not_a_crash():
    assert coverage([], set()) == {"coverage:no_annual_period": 1}


def test_format_prints_one_line_per_concept_in_dictionary_order():
    lines = list(format_coverage(coverage(selected("marriott"), _on_statement("marriott"))))
    assert lines[0].startswith("coverage revenue: ") and any(" derived=1" in x for x in lines)


def test_format_prints_statements_missing_when_present():
    from collections import Counter

    lines = list(format_coverage(Counter({"statements_missing": 3})))
    assert any("statements_missing" in x and "3" in x for x in lines)


def test_format_prints_statements_empty_when_present():
    from collections import Counter

    lines = list(format_coverage(Counter({"statements_empty": 2})))
    assert any("statements_empty" in x and "2" in x for x in lines)


def _tagged(**kw):
    """Values with their source tag: ``key=(value, tag)``, or a bare value with no tag."""
    out = {}
    for k, v in kw.items():
        value, tag = v if isinstance(v, tuple) else (v, None)
        out[k] = {"value": value, "unit": "USD", "label": k, "tag": tag}
    return out


_LTD_LEASES = "LongTermDebtAndCapitalLeaseObligations"
_CUR_LEASES = "LongTermDebtAndCapitalLeaseObligationsCurrent"
_LEASES = dict(finance_lease_noncurrent=20, finance_lease_current=2,
               operating_lease_noncurrent=300, operating_lease_current=30)


@pytest.mark.parametrize("debt, total, incl_leases", [
    # Debt tags without leases: every lease line is added.
    (dict(long_term_debt=(100, "LongTermDebtNoncurrent"), lt_debt_current=(10, "LongTermDebtCurrent")),
     110, 110 + 352),
    # Both debt lines hold their finance leases: only operating leases are added.
    (dict(long_term_debt=(100, _LTD_LEASES), lt_debt_current=(10, _CUR_LEASES)), 110, 110 + 330),
    # Only the noncurrent line holds them: the current finance lease is still added.
    (dict(long_term_debt=(100, _LTD_LEASES), lt_debt_current=(10, "LongTermDebtCurrent")),
     110, 110 + 332),
    # Only the current line holds them.
    (dict(long_term_debt=(100, "LongTermDebtNoncurrent"), lt_debt_current=(10, _CUR_LEASES)),
     110, 110 + 350),
    # The all-in total wins and holds both parts.
    (dict(long_term_debt=(100, "LongTermDebtNoncurrent"), debt_total=(500, "DebtAndCapitalLeaseObligations")),
     500, 500 + 330),
    # An all-in total without leases.
    (dict(long_term_debt=(100, "LongTermDebtNoncurrent"),
          debt_total=(500, "DebtLongtermAndShorttermCombinedAmount")), 500, 500 + 352),
    # A total with current maturities and leases, no noncurrent figure: it holds both parts.
    (dict(long_term_debt_incl_current=(150, "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"),
          short_term_debt=(5, "CommercialPaper")), 155, 155 + 330),
    # The same figure from two builds, one holding leases: counted as inside (never twice).
    (dict(long_term_debt=(100, _LTD_LEASES), lt_debt_current=(10, _CUR_LEASES),
          debt_total=(110, "DebtLongtermAndShorttermCombinedAmount")), 110, 110 + 330),
    # The lines beat a lease-inclusive noncurrent figure: they hold no leases.
    (dict(long_term_debt=(100, _LTD_LEASES), long_term_debt_lines=(300, "LongTermNotesPayable"),
          lt_debt_current=(10, "LongTermDebtCurrent")), 310, 310 + 352),
    # DebtCurrent replaces the lease-inclusive current line: the current lease is still added.
    (dict(long_term_debt=(100, _LTD_LEASES), lt_debt_current=(10, _CUR_LEASES),
          debt_current_total=(30, "DebtCurrent")), 130, 130 + 332),
    # A zero lease-inclusive line holds nothing.
    (dict(long_term_debt=(0, _LTD_LEASES), lt_debt_current=(10, "LongTermDebtCurrent")), 10, 10 + 352),
    (dict(long_term_debt_incl_current=(0, "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"),
          short_term_debt=(50, "CommercialPaper")), 50, 50 + 352),
    (dict(debt_total=(0, "DebtAndCapitalLeaseObligations")), 0, 0 + 352),
    (dict(long_term_debt=(100, "LongTermDebtNoncurrent"), lt_debt_current=(0, _CUR_LEASES)),
     100, 100 + 352),
    # The lines of a sum hold no leases.
    (dict(long_term_debt_lines=(100, "LongTermNotesPayable+SeniorLongTermNotes"),
          lt_debt_current=(10, _CUR_LEASES)), 110, 110 + 350),
])
def test_finance_leases_are_added_only_when_the_debt_does_not_hold_them(debt, total, incl_leases):
    out = compute_derived(_tagged(**debt, **_LEASES), debt_rule="concepts")
    assert out["total_debt"]["value"] == total
    assert out["total_debt_incl_leases"]["value"] == incl_leases


def test_finance_leases_are_always_added_on_the_tags_path():
    """The lease-inclusive tags are US-GAAP: the EU and register packs never carry them."""
    out = compute_derived(_tagged(long_term_debt=(100, _LTD_LEASES), **_LEASES), debt_rule="tags")
    assert out["total_debt_incl_leases"]["value"] == 100 + 352


@pytest.mark.parametrize("end, total, incl_leases", [
    # 14,326 + 2,130 hold 1,982 + 131 of finance leases; + 3,462 + 372 operating leases.
    ("2026-01-31", 16456000000, 16456000000 + 3462000000 + 372000000),
    ("2025-02-01", 15940000000, 15940000000 + 3582000000 + 353000000),
])
def test_target_counts_its_finance_leases_once(end, total, incl_leases):
    fx = fixture("target")
    (fy,) = [s for s in build_period_summaries(fx["facts"], company="t", company_current="t",
                                               statements=fx["statements"])
             if s.frequency == "annual" and s.period_end.isoformat() == end]
    assert fy.derived["total_debt"]["value"] == total
    assert fy.derived["total_debt_incl_leases"]["value"] == incl_leases


def test_bxp_total_debt_counts_its_lines_and_its_commercial_paper():
    fx = fixture("bxp")
    (fy,) = [s for s in build_period_summaries(fx["facts"], company="b", company_current="b",
                                               statements=fx["statements"])
             if s.frequency == "annual" and s.period_end.isoformat() == "2025-12-31"]
    # + term loans (OtherBorrowings) 797.1 and the undrawn line of credit 0 (Marc, 2026-12-22)
    assert fy.derived["total_debt"]["value"] == 4280067000 + 9806100000 + 976263000 + 797053000 + 750000000
    assert "LineOfCredit" not in fy.values["debt_components"]["tag"]     # undrawn: 0, no line


def test_debt_holding_every_lease_still_has_a_total_with_leases():
    """Boardwalk Pipeline FY2025: finance leases only, all inside the debt lines."""
    out = compute_derived(_tagged(long_term_debt=(100, _LTD_LEASES), lt_debt_current=(10, _CUR_LEASES),
                                  finance_lease_noncurrent=20, finance_lease_current=2),
                          debt_rule="concepts")
    assert out["total_debt_incl_leases"]["value"] == 110


def test_no_lease_line_no_total_with_leases():
    out = compute_derived(_tagged(long_term_debt=(100, _LTD_LEASES)), debt_rule="concepts")
    assert "total_debt_incl_leases" not in out


def _lines_tagged(on_statement, **kw):
    out = _tagged(**kw)
    for k in out:
        out[k]["on_statement"] = k in on_statement
    return out


@pytest.mark.parametrize("on_statement, values, expected", [
    # A credit line on the face and short-term debt only in a note: the note figure is most
    # likely the drawn line itself (Manhattan Bridge FY2025), so it is not added.
    ({"debt_components"}, dict(debt_components=(17601, "SecuredDebt+LineOfCredit"),
                               short_term_debt=(6245, "ShortTermBorrowings")), 17601),
    # The same note figure next to lines with no credit line is added, as before.
    ({"debt_components"}, dict(debt_components=(17601, "SecuredDebt+NotesPayable"),
                               short_term_debt=(6245, "ShortTermBorrowings")), 17601 + 6245),
    # A bank's other borrowings hold its short-term borrowings (Western Alliance FY2025: 5,240 on
    # the face, 3,848 of short-term borrowings in a note).
    ({"debt_components"}, dict(debt_components=(5240, "OtherBorrowings"),
                               short_term_debt=(3848, "ShortTermBorrowings")), 5240),
    # A note figure larger than the whole sum cannot be inside it: added.
    ({"debt_components"}, dict(debt_components=(1005, "SeniorNotes+OtherBorrowings"),
                               short_term_debt=(3000, "ShortTermBorrowings")), 4005),
    # A zero sum (an undrawn line only) is no drawn line: a note's figure is added.
    ({"debt_components"}, dict(debt_components=(0, "LineOfCredit"),
                               short_term_debt=(40, "ShortTermBorrowings")), 40),
    # Short-term debt on the face next to a credit line is a separate line: added.
    ({"debt_components", "short_term_debt"},
     dict(debt_components=(14086, "SeniorNotes+LineOfCredit"), short_term_debt=(750, "CommercialPaper")),
     14086 + 750),
])
def test_a_credit_line_does_not_take_short_term_debt_from_a_note(on_statement, values, expected):
    out = compute_derived(_lines_tagged(on_statement, **values), debt_rule="concepts")
    assert out["total_debt"]["value"] == expected


def test_a_debt_free_filer_with_an_undrawn_line_keeps_its_net_cash():
    values = _tagged(debt_components=(0, "LineOfCredit"), cash=500, operating_lease_noncurrent=80)
    out = compute_derived(values, debt_rule="concepts")
    assert out["total_debt"]["value"] == 0 and out["net_debt"]["value"] == -500
    assert out["total_debt_incl_leases"]["value"] == 80
