"""Standalone quarters derived from year-to-date rows (chantier 12, rules 1-5)."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal

from company_corpus.concepts.dictionary import load_dictionary
from company_corpus.concepts.quarters import (
    FORMULA_Q2,
    FORMULA_Q3,
    FORMULA_Q4,
    _rounding_unit,
    AMBIGUOUS,
    ambiguous_quarters,
    hidden_semiannual,
    metrics_from_ambiguous,
    metrics_from_derived,
    with_derived_quarters,
)
from company_corpus.concepts.summaries import _value
from company_corpus.financials import PeriodSummary


def at(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(hour=21, tzinfo=timezone.utc)


def row(concept, freq, start, end, value, known_at, filing_ref, **kw):
    out = {"concept": concept, "entity_scheme": "sec_cik", "entity_value": "0001652044",
           "valid_date": date.fromisoformat(end), "frequency": freq, "basis": "as_reported",
           "source_code": "sec", "period_start": date.fromisoformat(start) if start else None,
           "value": Decimal(value), "unit": "USD", "original_tag": "us-gaap:CapexTag",
           "filing_ref": filing_ref, "source_doc_id": f"doc-{filing_ref}",
           "known_at": at(known_at), "location": "CF", "conflict": False,
           "review_status": "reviewed", "on_statement": True}
    out.update(kw)
    return out


def ytd_year(concept="capex", **kw):
    return [row(concept, "quarterly", "2024-01-01", "2024-03-31", 12012, "2024-04-25", "Q1", **kw),
            row(concept, "semiannual", "2024-01-01", "2024-06-30", 25198, "2024-07-24", "Q2", **kw),
            row(concept, "ytd9", "2024-01-01", "2024-09-30", 38259, "2024-10-30", "Q3", **kw),
            row(concept, "annual", "2024-01-01", "2024-12-31", 52535, "2025-02-05", "FY", **kw)]


def derived(rows):
    return [r for r in rows if r.get("derived") is not None]


def by_end(rows):
    return {r["valid_date"].isoformat(): r for r in derived(rows)}


def test_ytd_filer_gets_q2_q3_q4():
    rows = ytd_year()
    out = with_derived_quarters(rows)
    assert out[:4] == rows
    got = by_end(out)
    assert {k: v["value"] for k, v in got.items()} == {
        "2024-06-30": Decimal(13186), "2024-09-30": Decimal(13061), "2024-12-31": Decimal(14276)}
    assert [got[k]["derived"] for k in ("2024-06-30", "2024-09-30", "2024-12-31")] == [
        FORMULA_Q2, FORMULA_Q3, FORMULA_Q4]
    assert (FORMULA_Q2, FORMULA_Q3, FORMULA_Q4) == ("6M - Q1", "9M - 6M", "FY - 9M")
    for r in got.values():
        assert r["frequency"] == "quarterly"
        assert r["location"] == "derived"
        assert r["original_tag"] == "derived:us-gaap:CapexTag"
        assert r["concept"] == "capex" and r["unit"] == "USD"
    assert [got[k]["period_start"] for k in ("2024-06-30", "2024-09-30", "2024-12-31")] == [
        date(2024, 4, 1), date(2024, 7, 1), date(2024, 10, 1)]
    assert [r["valid_date"] for r in derived(out)] == [
        date(2024, 6, 30), date(2024, 9, 30), date(2024, 12, 31)]


def test_known_at_is_the_later_inputs():
    rows = ytd_year()
    q2 = by_end(with_derived_quarters(rows))["2024-06-30"]
    six = rows[1]
    assert (q2["known_at"], q2["filing_ref"], q2["source_doc_id"]) == (
        six["known_at"], six["filing_ref"], six["source_doc_id"])
    q4 = by_end(with_derived_quarters(rows))["2024-12-31"]
    assert q4["filing_ref"] == "FY"


def test_filed_quarter_wins():
    filed = row("capex", "quarterly", "2024-04-01", "2024-06-30", 99999, "2024-07-24", "Q2")
    rows = ytd_year()[:2] + [filed]
    snapshot = dict(filed)
    out = with_derived_quarters(rows)
    assert derived(out) == []
    assert out == rows and out[2] == snapshot


def test_missing_input_gives_nothing():
    rows = ytd_year()[1:3]  # no Q1, no FY
    got = by_end(with_derived_quarters(rows))
    assert list(got) == ["2024-09-30"]
    assert got["2024-09-30"]["value"] == Decimal(13061)
    assert got["2024-09-30"]["derived"] == FORMULA_Q3


def test_non_money_and_instant_excluded():
    eps = ytd_year("eps_diluted", unit="USD/shares")
    instant = [dict(r, period_start=r["period_start"]) for r in ytd_year("cash")]
    out = with_derived_quarters(eps + instant)
    assert derived(out) == []


def test_negative_difference_kept():
    rows = [row("capex", "quarterly", "2024-01-01", "2024-03-31", 500, "2024-04-25", "Q1"),
            row("capex", "semiannual", "2024-01-01", "2024-06-30", 300, "2024-07-24", "Q2")]
    (q2,) = derived(with_derived_quarters(rows))
    assert q2["value"] == Decimal(-200)


def test_not_a_quarter_skipped():
    counters = Counter()
    # Same start, but the year closes five months after the 9M end: the span is no quarter.
    rows = [row("capex", "ytd9", "2024-01-01", "2024-09-30", 38259, "2024-10-30", "Q3"),
            row("capex", "annual", "2024-01-01", "2025-01-31", 60000, "2025-03-20", "FY")]
    assert derived(with_derived_quarters(rows, counters=counters)) == []
    assert counters["quarters:not_a_quarter"] == 1
    # A 9M whose start differs from the FY's never pairs and counts nothing.
    counters = Counter()
    rows = [row("capex", "ytd9", "2023-11-01", "2024-07-31", 30000, "2024-08-30", "Q3"),
            row("capex", "annual", "2024-01-01", "2024-12-31", 52535, "2025-02-05", "FY")]
    assert derived(with_derived_quarters(rows, counters=counters)) == []
    assert counters["quarters:not_a_quarter"] == 0


def test_off_calendar_fiscal_year():
    rows = [row("capex", "quarterly", "2024-06-01", "2024-08-31", 2000, "2024-09-10", "Q1"),
            row("capex", "semiannual", "2024-06-01", "2024-11-30", 4500, "2024-12-10", "Q2")]
    (q2,) = derived(with_derived_quarters(rows))
    assert q2["valid_date"] == date(2024, 11, 30)
    assert q2["period_start"] == date(2024, 9, 1)
    assert q2["value"] == Decimal(2500)


def test_known_at_is_the_later_of_both_inputs():
    """A derived row is known when both inputs are: a 9M first seen after the FY (a new
    filer's comparatives) makes the derived Q4 known with the 9M, not with the FY."""
    fy = row("capex", "annual", "2024-01-01", "2024-12-31", 400, "2025-03-01", "FY")
    nine = row("capex", "ytd9", "2024-01-01", "2024-09-30", 290, "2025-11-01", "Q3-25")
    (q4,) = derived(with_derived_quarters([fy, nine]))
    assert (q4["known_at"], q4["filing_ref"], q4["source_doc_id"]) == (
        nine["known_at"], "Q3-25", nine["source_doc_id"])
    assert q4["original_tag"] == "derived:" + fy["original_tag"] and q4["value"] == 110


def test_restated_six_month_used():
    restated = row("capex", "semiannual", "2024-01-01", "2024-06-30", 26000, "2025-07-23", "Q2-25")
    rows = [ytd_year()[0], restated]
    (q2,) = derived(with_derived_quarters(rows))
    assert q2["value"] == Decimal(26000 - 12012)
    assert q2["known_at"] == restated["known_at"] and q2["filing_ref"] == "Q2-25"


def test_idempotent():
    rows = ytd_year() + ytd_year("revenue")
    once = with_derived_quarters(rows)
    assert with_derived_quarters(once) == once
    assert len(derived(once)) == 6


def test_standalone_filer_unchanged():
    rows = [row("capex", "quarterly", "2024-01-01", "2024-03-31", 100, "2024-04-25", "Q1"),
            row("capex", "quarterly", "2024-04-01", "2024-06-30", 110, "2024-07-24", "Q2"),
            row("capex", "quarterly", "2024-07-01", "2024-09-30", 120, "2024-10-30", "Q3"),
            row("capex", "semiannual", "2024-01-01", "2024-06-30", 210, "2024-07-24", "Q2"),
            row("capex", "ytd9", "2024-01-01", "2024-09-30", 330, "2024-10-30", "Q3"),
            row("capex", "annual", "2024-01-01", "2024-12-31", 470, "2025-02-05", "FY")]
    snapshot = [dict(r) for r in rows]
    out = with_derived_quarters(rows)
    assert out[:6] == snapshot
    (q4,) = derived(out)
    assert (q4["valid_date"], q4["value"], q4["derived"]) == (date(2024, 12, 31), Decimal(140),
                                                             FORMULA_Q4)


def _chain_rows(**derived_kw):
    q2 = row("capex", "quarterly", "2024-04-01", "2024-06-30", 13186, "2024-07-24", "Q2",
             location="derived", original_tag="derived:us-gaap:CapexTag", **derived_kw)
    six = row("capex", "semiannual", "2024-04-01", "2024-09-30", 26247, "2024-10-30", "Q3")
    return [q2, six]


def test_never_chained_from_a_derived_row():
    rows = _chain_rows(derived=FORMULA_Q2)
    assert with_derived_quarters(rows) == rows


def test_never_chained_when_the_derived_key_was_dropped():
    rows = _chain_rows()  # a projection lost the `derived` key: the tag still says derived
    assert "derived" not in rows[0]
    assert with_derived_quarters(rows) == rows


def test_derived_total_is_a_valid_input():
    rows = [dict(r, location="derived", original_tag="computed:us-gaap:CapexTag")
            for r in ytd_year()]
    got = by_end(with_derived_quarters(rows))
    assert got["2024-06-30"]["value"] == Decimal(13186)
    assert got["2024-06-30"]["original_tag"] == "derived:computed:us-gaap:CapexTag"


def test_unit_or_basis_mismatch_does_not_pair():
    q1, six = ytd_year()[:2]
    assert derived(with_derived_quarters([q1, dict(six, unit="EUR")])) == []
    assert derived(with_derived_quarters([q1, dict(six, basis="restated")])) == []


def test_two_bases_side_by_side():
    rows = ytd_year() + ytd_year(basis="restated")
    out = derived(with_derived_quarters(rows))
    assert len(out) == 6
    for basis in ("as_reported", "restated"):
        assert [r["value"] for r in out if r["basis"] == basis] == [
            Decimal(13186), Decimal(13061), Decimal(14276)]


def test_conflict_is_either_input_on_statement_is_both():
    q1, six = ytd_year()[:2]
    (q2,) = derived(with_derived_quarters([dict(q1, conflict=True), six]))
    assert q2["conflict"] is True and q2["on_statement"] is True
    (q2,) = derived(with_derived_quarters([q1, dict(six, on_statement=False)]))
    assert q2["conflict"] is False and q2["on_statement"] is False
    (q2,) = derived(with_derived_quarters([dict(q1, on_statement=False), six]))
    assert q2["on_statement"] is False


def test_duplicate_six_month_gives_one_quarter():
    q1, six = ytd_year()[:2]
    (q2,) = derived(with_derived_quarters([q1, six, dict(six)]))
    assert q2["value"] == Decimal(13186)


def test_filed_quarter_checked_before_the_band():
    counters = Counter()
    rows = [row("capex", "ytd9", "2024-01-01", "2024-09-30", 38259, "2024-10-30", "Q3"),
            row("capex", "annual", "2024-01-01", "2025-01-31", 60000, "2025-03-20", "FY"),
            row("capex", "quarterly", "2024-11-01", "2025-01-31", 21000, "2025-03-20", "FY")]
    assert with_derived_quarters(rows, counters=counters) == rows
    assert counters["quarters:not_a_quarter"] == 0


# --- Derived markers (spec rules 6, 8, 10) -----------------------------------------------------

def test_value_carries_derived_formula():
    d = load_dictionary()
    out = with_derived_quarters(ytd_year())
    q2 = by_end(out)["2024-06-30"]
    assert _value(q2, d, ("us-gaap",))["derived"] == "6M - Q1"
    assert _value(out[0], d, ("us-gaap",))["derived"] is None


def test_value_tag_of_a_derived_row_is_the_filed_tag():
    d = load_dictionary()
    out = with_derived_quarters(ytd_year("net_income", original_tag="us-gaap:ProfitLoss"))
    assert {_value(r, d, ("us-gaap",))["tag"] for r in out} == {"ProfitLoss"}


def test_derived_net_income_keeps_the_mixed_equity_base_gate():
    d = load_dictionary()
    out = with_derived_quarters(ytd_year("net_income", original_tag="us-gaap:ProfitLoss"))
    filed_ni, derived_ni = (_value(r, d, ("us-gaap",)) for r in (out[0], by_end(out)["2024-06-30"]))
    base = {"equity": _tv(1000, "StockholdersEquity"),
            "noncontrolling_interest": _tv(300, "MinorityInterest"),
            "shares_outstanding": _tv(10, "CommonStockSharesOutstanding")}
    ungated = _summary({**base, "net_income": _tv(100, "NetIncomeLoss")}).derived
    assert "book_value_per_share" in ungated  # the fixture does reach the gate
    for ni in (filed_ni, derived_ni):
        got = _summary({**base, "net_income": ni}).derived
        assert "book_value_per_share" not in got
        assert "tangible_book_value_per_share" not in got


def test_hidden_semiannual_only_where_a_quarter_ends():
    out = with_derived_quarters(ytd_year())
    assert hidden_semiannual(out) == {date(2024, 6, 30)}
    # a quarter of another concept hides the 6-month row too
    other_concept_q = [row("revenue", "quarterly", "2024-04-01", "2024-06-30", 5, "2024-07-24",
                           "Q2")]
    assert hidden_semiannual(ytd_year()[1:2] + other_concept_q) == {date(2024, 6, 30)}
    # semiannual-only issuer: keeps its 6-month rows
    semi = [row("capex", "semiannual", "2023-01-01", "2023-06-30", 10, "2023-08-01", "H1"),
            row("capex", "annual", "2023-01-01", "2023-12-31", 30, "2024-03-01", "FY")]
    assert hidden_semiannual(with_derived_quarters(semi)) == set()
    # another issuer's quarter does not hide this issuer's 6-month row
    foreign = [row("capex", "quarterly", "2024-04-01", "2024-06-30", 5, "2024-07-24", "X",
                   entity_value="0000000001")]
    assert hidden_semiannual(ytd_year()[1:2] + foreign) == set()


def test_hidden_semiannual_switcher_keeps_its_semiannual_years():
    rows = [row("capex", "semiannual", "2022-01-01", "2022-06-30", 10, "2022-08-01", "H1"),
            row("capex", "annual", "2022-01-01", "2022-12-31", 30, "2023-03-01", "FY22")]
    rows += ytd_year()
    assert hidden_semiannual(with_derived_quarters(rows)) == {date(2024, 6, 30)}



def test_hidden_keeps_existing_cases():
    """Spec 13 R1 keeps every case of chantier 12 (the two tests above, unchanged)."""
    test_hidden_semiannual_only_where_a_quarter_ends()
    test_hidden_semiannual_switcher_keeps_its_semiannual_years()


def test_fy_end_h2_of_a_quarterly_filer_is_hidden():
    """Spec 13 R1: the H2 at the fiscal year-end is redundant (derived Q4, year with filed Q1)."""
    rows = ytd_year() + [row("capex", "semiannual", "2024-07-01", "2024-12-31", 27337,
                             "2025-02-05", "FY")]
    assert hidden_semiannual(with_derived_quarters(rows)) == {date(2024, 6, 30),
                                                              date(2024, 12, 31)}


def test_semiannual_reporter_with_a_9m_keeps_h1_h2():
    """Spec 13 R1 (Ruling B1-1): derived Q3/Q4 in a year with no filed quarter never hide."""
    rows = [row("capex", "semiannual", "2024-01-01", "2024-06-30", 25198, "2024-07-24", "H1"),
            row("capex", "semiannual", "2024-07-01", "2024-12-31", 27337, "2025-02-05", "FY"),
            row("capex", "ytd9", "2024-01-01", "2024-09-30", 38259, "2024-10-30", "9M"),
            row("capex", "annual", "2024-01-01", "2024-12-31", 52535, "2025-02-05", "FY")]
    out = with_derived_quarters(rows)
    assert {r["derived"] for r in derived(out)} == {FORMULA_Q3, FORMULA_Q4}
    assert hidden_semiannual(out) == set()


def test_missing_q1_keeps_the_6m():
    """Spec 13 R1: no Q1, no derived Q2: the 6M fills a gap and stays."""
    rows = ytd_year()[1:] + [row("capex", "quarterly", "2024-07-01", "2024-09-30", 13061,
                                 "2024-10-30", "Q3")]
    assert date(2024, 6, 30) not in hidden_semiannual(with_derived_quarters(rows))


def test_lost_formula_does_not_hide():
    """Spec 13 R1: a derived quarter whose formula and later input are unknown never hides."""
    rows = [row("capex", "semiannual", "2024-07-01", "2024-12-31", 27337, "2025-02-05", "FY"),
            row("capex", "quarterly", "2024-10-01", "2024-12-31", 14276, "2025-02-05", "FY",
                original_tag="derived:us-gaap:CapexTag")]
    assert hidden_semiannual(rows) == set()


def test_hidden_any_basis_hides():
    """Spec 13 R1: a filed quarter of any concept, basis or source hides the 6M."""
    rows = ytd_year()[1:2] + [row("revenue", "quarterly", "2024-04-01", "2024-06-30", 5,
                                  "2024-07-24", "Q2", basis="parent")]
    assert hidden_semiannual(rows) == {date(2024, 6, 30)}


def test_hidden_exact_date_only():
    """Spec 13 R1: a quarter hides only the 6M ending on its exact ``valid_date``."""
    rows = [row("capex", "quarterly", "2024-03-30", "2024-06-29", 5, "2024-07-24", "Q2"),
            row("capex", "semiannual", "2024-01-01", "2024-06-30", 10, "2024-07-24", "H1")]
    assert hidden_semiannual(rows) == set()


def test_hidden_looks_up_inputs_only_at_semiannual_ends(monkeypatch):
    """Review fix: the later input is looked up only for derived quarters ending at a 6-month
    end, at most once per such end (bounded, not O(derived x rows))."""
    import company_corpus.concepts.quarters as quarters

    rows = []
    for y in range(2015, 2025):
        rows += [row("capex", "quarterly", f"{y}-01-01", f"{y}-03-31", 10, f"{y}-04-25", "Q1"),
                 row("capex", "semiannual", f"{y}-01-01", f"{y}-06-30", 25, f"{y}-07-24", "H1"),
                 row("capex", "ytd9", f"{y}-01-01", f"{y}-09-30", 38, f"{y}-10-30", "9M"),
                 row("capex", "annual", f"{y}-01-01", f"{y}-12-31", 52, f"{y + 1}-02-05", "FY")]
    out = with_derived_quarters(rows)
    calls = []
    real = quarters._derived_inputs
    monkeypatch.setattr(quarters, "_derived_inputs",
                        lambda r, rs: calls.append(r) or real(r, rs))
    hidden = hidden_semiannual(out)
    semi_ends = {r["valid_date"] for r in out if r["frequency"] == "semiannual"}
    assert hidden == semi_ends
    assert 0 < len(calls) <= len(semi_ends)

def _summary(values):
    return PeriodSummary(period_end=date(2024, 6, 30), frequency="quarterly",
                         publication_date=date(2024, 7, 24), sec_form="10-Q", accession="Q2",
                         company="X", company_current="X", values=values)


def _v(value, derived=None):
    return {"value": value, "unit": "USD", "label": "", "tag": "", "location": "CF",
            "conflict": False, "on_statement": True, "derived": derived}


def _tv(value, tag, derived=None):
    return {**_v(value, derived), "tag": tag}


def test_metrics_from_derived():
    mixed = _summary({"cfo": _v(50000), "capex": _v(13186, FORMULA_Q2),
                      "revenue": _v(200000), "net_income": _v(30000)})
    assert "net_margin" in mixed.derived
    assert metrics_from_derived(mixed) == frozenset(
        {"free_cash_flow", "fcf_margin", "capex_intensity", "cash_conversion", "total_payout"})
    filed = _summary({"cfo": _v(50000), "capex": _v(13186)})
    assert metrics_from_derived(filed) == frozenset()
    # values without a "derived" key (older producers) count as filed
    bare = _summary({"cfo": {"value": 50000, "unit": "USD"}, "capex": {"value": 1, "unit": "USD"}})
    assert metrics_from_derived(bare) == frozenset()


def test_metrics_from_derived_marks_a_metric_present_both_ways_but_different():
    s = _summary({"cfo": _v(100), "capex": _v(40), "dividends_paid": _v(10),
                  "buybacks": _v(20, FORMULA_Q2)})
    without = _summary({"cfo": _v(100), "capex": _v(40), "dividends_paid": _v(10)}).derived
    assert "total_payout" in without and without["total_payout"] != s.derived["total_payout"]
    assert metrics_from_derived(s) == frozenset({"total_payout"})


def test_rows_from_base_carries_the_derived_formula():
    """Spec rule 8, §4: a derived reported row never looks filed on the corpus rows path."""
    from company_corpus.financials import rows_from_base

    s = PeriodSummary(period_end=date(2024, 6, 30), frequency="quarterly",
                      publication_date=date(2024, 7, 24), sec_form="10-Q", accession="Q2",
                      company="x", company_current="x",
                      values={"capex": {"value": 13186, "unit": "USD", "label": "Capex",
                                        "tag": "CapexTag", "derived": FORMULA_Q2},
                              "revenue": {"value": 1, "unit": "USD", "label": "Revenue",
                                          "tag": "Revenues", "derived": None},
                              "cfo": {"value": 2, "unit": "USD", "label": "CFO", "tag": "C"}})
    rows = {r["concept"]: r for r in rows_from_base({}, s) if r["kind"] == "reported"}
    assert rows["capex"]["derived"] == "6M - Q1"
    assert rows["revenue"]["derived"] is None and rows["cfo"]["derived"] is None


def test_h2_six_month_and_q3_do_not_pair():
    """Only year-to-date chains subtract: an H2 6-month row (starting mid-year) and a Q3 sharing
    its start are no 6M and Q1, so no quarter labelled "6M - Q1" is derived from them."""
    counters = Counter()
    rows = [row("capex", "semiannual", "2024-01-01", "2024-06-30", 25198, "2024-07-24", "H1"),
            row("capex", "semiannual", "2024-07-01", "2024-12-31", 27337, "2025-02-05", "FY"),
            row("capex", "quarterly", "2024-07-01", "2024-09-30", 13061, "2024-10-30", "Q3"),
            row("capex", "annual", "2024-01-01", "2024-12-31", 52535, "2025-02-05", "FY")]
    assert derived(with_derived_quarters(rows, counters=counters)) == []
    assert counters["quarters:not_year_to_date"] == 1
    # no H1 but a 9M: the H2 starts inside it; the Q4 is FY - 9M, never "6M - Q1"
    nine = row("capex", "ytd9", "2024-01-01", "2024-09-30", 38259, "2024-10-30", "Q3")
    (q4,) = derived(with_derived_quarters(rows[1:] + [nine]))
    assert (q4["derived"], q4["value"]) == (FORMULA_Q4, Decimal(52535 - 38259))
    # the same Q1 and 6M of a year-to-date filer still pair, with or without the FY
    assert [r["derived"] for r in derived(with_derived_quarters(ytd_year()[:2]))] == [FORMULA_Q2]


def test_group_periods_keeps_semiannual_summaries_of_an_issuer_filing_no_quarters():
    """Spec rules 6, 10: a semi-annual reporter with a single 9-month YTD gets derived quarters
    for that year, which must not remove its semiannual summaries (only filed quarters count)."""
    from company_corpus.concepts.summaries import group_periods, with_quarters

    rows = []
    for y in (2021, 2022, 2023):
        rows += [row("capex", "semiannual", f"{y}-01-01", f"{y}-06-30", 10 * y, f"{y}-08-01",
                     f"H{y}"),
                 row("capex", "annual", f"{y}-01-01", f"{y}-12-31", 30 * y, f"{y + 1}-03-01",
                     f"F{y}")]
    rows.append(row("capex", "ytd9", "2022-01-01", "2022-09-30", 20 * 2022, "2022-11-01", "9M22"))
    full = with_quarters(rows)
    assert derived(full)  # the 9M does give derived quarters
    duration, _, allowed = group_periods(full)
    assert "semiannual" in allowed and "quarterly" not in allowed
    assert sorted(end.year for end, f in duration if f == "semiannual") == [2021, 2022, 2023]


_FLOWS = ("capex", "revenue", "net_income")


def _semiannual_years(years, h2=()):
    """H1 and FY of each year (H2 too for the years in ``h2``), for capex, revenue, net income."""
    out = []
    for c in _FLOWS:
        for y in years:
            out += [row(c, "semiannual", f"{y}-01-01", f"{y}-06-30", 10 * y, f"{y}-08-01",
                        f"H{y}"),
                    row(c, "annual", f"{y}-01-01", f"{y}-12-31", 30 * y, f"{y + 1}-03-01",
                        f"F{y}")]
            if y in h2:
                out.append(row(c, "semiannual", f"{y}-07-01", f"{y}-12-31", 20 * y,
                               f"{y + 1}-03-01", f"F{y}"))
    return out


def _summaries(rows):
    from company_corpus.concepts.store_summaries import summaries_from_rows

    return {(s.period_end.isoformat(), s.frequency): s
            for s in summaries_from_rows(rows, company="X")}


def test_semiannual_then_quarterly_gets_old_h1_h2():
    """Spec 13 R2: semiannual summaries are decided per period, so the older semiannual years of
    a later quarterly filer get summaries (and metrics); its quarterly year's H1 stays hidden."""
    from company_corpus.concepts.summaries import group_periods, with_quarters

    rows = _semiannual_years((2016, 2017, 2018))
    for c in _FLOWS:
        rows += ytd_year(c)
    duration, _, allowed = group_periods(with_quarters(rows))
    semi = {end for end, f in duration if f == "semiannual"}
    assert {date(y, 6, 30) for y in (2016, 2017, 2018)} <= semi
    assert date(2024, 6, 30) not in semi
    assert "quarterly" in allowed
    got = _summaries(rows)
    for y in (2016, 2017, 2018):
        assert got[(f"{y}-06-30", "semi-annual")].derived  # metrics (net margin...)
    assert ("2024-06-30", "semi-annual") not in got
    assert {("2024-03-31", "quarterly"), ("2024-06-30", "quarterly")} <= got.keys()


def test_old_semiannual_year_with_a_9m_overlaps():
    """Spec 13 R2 (Marc 2026-12-01): an older semiannual year with a 9M keeps its quarterly
    Q3/Q4 summaries (the issuer files quarters later) and gains its H1/H2 ones (overlap)."""
    rows = _semiannual_years((2016, 2017, 2018), h2=(2017,))
    for c in _FLOWS:
        rows.append(row(c, "ytd9", "2017-01-01", "2017-09-30", 20 * 2017, "2017-11-01", "9M17"))
        rows += ytd_year(c)
    got = _summaries(rows)
    assert {("2017-06-30", "semi-annual"), ("2017-12-31", "semi-annual"),
            ("2017-09-30", "quarterly"), ("2017-12-31", "quarterly")} <= got.keys()


def test_transition_year():
    """Spec 13 R2: H1 filed as semiannual, then a filed Q3: the H1 keeps its summary (no quarter
    ends there), the Q3 and the derived Q4 get quarterly ones."""
    rows = []
    for c in _FLOWS:
        rows += [row(c, "semiannual", "2019-01-01", "2019-06-30", 100, "2019-08-01", "H1"),
                 row(c, "quarterly", "2019-07-01", "2019-09-30", 60, "2019-11-01", "Q3"),
                 row(c, "ytd9", "2019-01-01", "2019-09-30", 160, "2019-11-01", "Q3"),
                 row(c, "annual", "2019-01-01", "2019-12-31", 230, "2020-03-01", "FY")]
    got = _summaries(rows)
    assert {("2019-06-30", "semi-annual"), ("2019-09-30", "quarterly"),
            ("2019-12-31", "quarterly")} <= got.keys()
    assert got[("2019-12-31", "quarterly")].values["capex"]["derived"] == FORMULA_Q4


def _derived_capex_summary():
    return _summary({"cfo": _v(50000), "capex": _v(14276000000, FORMULA_Q4),
                     "revenue": _v(200000), "net_income": _v(30000)})


def test_render_summary_html_marks_derived_values():
    """Anti-goal: a derived value presented as filed. The formula sits next to the value and the
    caption says derived values are computed from filed year-to-date values."""
    from company_corpus.financials import render_summary_html

    html = render_summary_html(_derived_capex_summary())
    assert "14,276,000,000 (derived: FY - 9M)" in html
    assert "computed from filed year-to-date values" in html
    assert "50,000 (derived" not in html
    plain = render_summary_html(_summary({"cfo": _v(50000), "capex": _v(1)}))
    assert "derived:" not in plain and "year-to-date" not in plain


def test_summary_text_marks_derived_values():
    from company_corpus.pipeline import _summary_text

    text = _summary_text(_derived_capex_summary())
    lines = text.splitlines()
    assert any(line.endswith(": 14276000000 USD (derived: FY - 9M)") for line in lines)
    assert any(line.endswith(": 50000 USD") for line in lines)
    assert "computed from filed year-to-date values" in text
    assert "year-to-date" not in _summary_text(_summary({"cfo": _v(50000), "capex": _v(1)}))


def test_rows_from_base_marks_metrics_resting_on_a_derived_value():
    """Spec rule 8 on the corpus rows path: a metric computed from a derived value is marked."""
    from company_corpus.financials import DERIVED_INPUT, rows_from_base

    s = _derived_capex_summary()
    rows = {r["concept"]: r for r in rows_from_base({}, s) if r["kind"] == "derived"}
    marked = {k for k, r in rows.items() if r["derived"] is not None}
    assert marked == metrics_from_derived(s) and "free_cash_flow" in marked
    assert rows["free_cash_flow"]["derived"] == DERIVED_INPUT
    assert rows["net_margin"]["derived"] is None
    filed = rows_from_base({}, _summary({"cfo": _v(50000), "capex": _v(1)}))
    assert all(r["derived"] is None for r in filed if r["kind"] == "derived")


def test_trailing_twelve_month_spans_do_not_block_year_to_date_chains():
    """Some issuers (Amazon) file trailing-twelve-month flows in the annual band (Jul-Jun,
    Oct-Sep...): they are no fiscal years, so the year-to-date chain still gives Q2, Q3 and Q4."""
    ttm = [row("cfo", "annual", s, e, 1, "2024-10-30", "Q3")
           for s, e in (("2023-04-01", "2024-03-31"), ("2023-07-01", "2024-06-30"),
                        ("2023-10-01", "2024-09-30"))]
    ttm += [row("cfo", "semiannual", "2023-07-01", "2023-12-31", 1, "2024-02-01", "FY23")]
    counters = Counter()
    got = by_end(with_derived_quarters(ytd_year() + ttm, counters=counters))
    assert sorted(got) == ["2024-06-30", "2024-09-30", "2024-12-31"]
    assert counters["quarters:not_year_to_date"] == 0


_T22_FLOWS = ("revenue", "net_income", "cfo")


def _year_2019(*parts):
    """One fiscal year 2019 of revenue, net income and CFO rows: ``parts`` among q1, h1, q3,
    ytd9, h2 (the FY is always there)."""
    spans = {"q1": ("quarterly", "2019-01-01", "2019-03-31", 10, "2019-04-30"),
             "h1": ("semiannual", "2019-01-01", "2019-06-30", 22, "2019-07-30"),
             "q3": ("quarterly", "2019-07-01", "2019-09-30", 13, "2019-10-30"),
             "ytd9": ("ytd9", "2019-01-01", "2019-09-30", 35, "2019-10-30"),
             "h2": ("semiannual", "2019-07-01", "2019-12-31", 26, "2020-02-15")}
    out = []
    for c in _T22_FLOWS:
        for part in parts:
            freq, start, end, value, known = spans[part]
            out.append(row(c, freq, start, end, value, known, part.upper()))
        out.append(row(c, "annual", "2019-01-01", "2019-12-31", 48, "2020-02-15", "FY"))
    return out


def _semi_ends(rows):
    return {end for end, f in _summaries(rows) if f == "semi-annual"}


def test_h2_without_q4_stays_visible():
    """Spec 14 §5.5 (agent's call, delegated by Marc; reverses ruling T2-2): no 9M, so no Q4
    covers the H2 end; the H2 stays visible and lets a reader infer the missing quarter."""
    rows = _year_2019("q1", "h1", "q3", "h2")
    assert hidden_semiannual(with_derived_quarters(rows)) == {date(2019, 6, 30)}
    assert _semi_ends(rows) == {"2019-12-31"}


def test_h2_without_q3_stays_visible():
    """Spec 14 §5.5 (agent's call, delegated by Marc; reverses ruling T2-2): no Q3 starts at
    the H2 start, so the H2 stays visible."""
    rows = _year_2019("q1", "h1", "h2")
    assert hidden_semiannual(with_derived_quarters(rows)) == {date(2019, 6, 30)}
    assert _semi_ends(rows) == {"2019-12-31"}


def test_fy_end_h2_with_9m_hidden_no_semiannual_summary():
    """Spec 13 R1 at summary level: a quarterly filer's tagged H2 with a 9M gives no summary."""
    rows = _year_2019("q1", "h1", "ytd9", "h2")
    assert hidden_semiannual(with_derived_quarters(rows)) == {date(2019, 6, 30),
                                                              date(2019, 12, 31)}
    assert _semi_ends(rows) == set()
    assert ("2019-12-31", "quarterly") in _summaries(rows)


def test_semiannual_reporter_h2_kept():
    """Ruling T2-2 only hides an H2 in a fiscal year with a filed quarter: a semiannual reporter
    keeps its H1 and H2, with or without a 9M."""
    for parts in (("h1", "h2"), ("h1", "ytd9", "h2")):
        rows = _year_2019(*parts)
        assert hidden_semiannual(with_derived_quarters(rows)) == set(), parts
        got = _summaries(rows)
        assert {e for e, f in got if f == "semi-annual"} == {"2019-06-30", "2019-12-31"}, parts
        assert got[("2019-12-31", "semi-annual")].derived, parts  # metrics exist


# Spec 13 R3: a TTM metric resting on derived quarters is marked.
_TTM_SCALE = {"revenue": 100, "net_income": 10, "cfo": 20, "capex": 5}
_QUARTERS = (("01-01", "03-31", "05-01"), ("04-01", "06-30", "08-01"),
             ("07-01", "09-30", "11-01"), ("10-01", "12-31", None))


def _ttm_rows_for(years, *, quarters=(1,), ytd=("6M", "9M")):
    """Filed rows of the four TTM flows: the given standalone quarters, the year-to-date totals
    named in ``ytd`` and the FY, for each year."""
    out = []
    for c, k in _TTM_SCALE.items():
        for y in years:
            fy_known = f"{y + 1}-02-05"
            for q in quarters:
                start, end, known = _QUARTERS[q - 1]
                out.append(row(c, "quarterly", f"{y}-{start}", f"{y}-{end}", (10 + q) * k + y,
                               f"{y}-{known}" if known else fy_known, f"Q{q}{y}"))
            if "6M" in ytd:
                out.append(row(c, "semiannual", f"{y}-01-01", f"{y}-06-30", 25 * k + 2 * y,
                               f"{y}-08-01", f"Q2{y}"))
            if "9M" in ytd:
                out.append(row(c, "ytd9", f"{y}-01-01", f"{y}-09-30", 38 * k + 3 * y,
                               f"{y}-11-01", f"Q3{y}"))
            out.append(row(c, "annual", f"{y}-01-01", f"{y}-12-31", 52 * k + 4 * y, fy_known,
                           f"FY{y}"))
    return out


def test_ttm_marked_when_window_holds_derived_q2_q3():
    got = _summaries(_ttm_rows_for((2023, 2024)))
    q2 = got[("2024-06-30", "quarterly")]
    assert {"fcf_margin_ttm", "net_margin_ttm"} <= q2.ttm.keys()
    assert {"fcf_margin_ttm", "net_margin_ttm"} <= q2.ttm_from_derived
    assert q2.ttm_from_derived <= q2.ttm.keys()
    annual = got[("2024-12-31", "annual")]
    assert "net_margin_ttm" in annual.ttm
    assert annual.ttm_from_derived == frozenset()


def test_ttm_not_marked_for_a_standalone_filer():
    got = _summaries(_ttm_rows_for((2023, 2024), quarters=(1, 2, 3, 4), ytd=()))
    assert "net_margin_ttm" in got[("2024-06-30", "quarterly")].ttm
    assert all(s.ttm_from_derived == frozenset() for s in got.values())


def test_ttm_only_derived_q4_not_marked():
    """Spec 12 rule 7: a derived Q4 never enters TTM (the Q4 rule reads FY - 9M itself)."""
    got = _summaries(_ttm_rows_for((2023, 2024), quarters=(1, 2, 3), ytd=("9M",)))
    q4 = got[("2024-12-31", "quarterly")]
    assert q4.values["revenue"]["derived"] == FORMULA_Q4
    assert "net_margin_ttm" in q4.ttm
    assert q4.ttm_from_derived == frozenset()


def test_ttm_gap_gives_no_ttm_no_mark():
    rows = (_ttm_rows_for((2023,), quarters=(1, 2, 3, 4), ytd=())
            + _ttm_rows_for((2024,), quarters=(1, 4), ytd=("6M",)))
    got = _summaries(rows)
    q4 = got[("2024-12-31", "quarterly")]
    assert "fcf_margin_ttm" not in q4.ttm
    assert q4.ttm_from_derived == frozenset()
    # a mark only ever names a TTM value present; the derived Q2's own window is marked
    assert all(s.ttm_from_derived <= s.ttm.keys() for s in got.values())
    assert got[("2024-06-30", "quarterly")].ttm_from_derived == {"fcf_margin_ttm",
                                                                 "net_margin_ttm"}


def test_period_summary_default_has_no_ttm_marks():
    s = _summary({"cfo": _v(1)})
    assert s.ttm_from_derived == frozenset()


def _ttm_marked_summary():
    s = _summary({"cfo": _v(50000), "capex": _v(1), "revenue": _v(200000),
                  "net_income": _v(30000)})
    s.ttm = {"net_margin_ttm": {"value": 15.0, "unit": "%", "label": "Net margin (TTM)",
                                "sector_relevant": True},
             "fcf_margin_ttm": {"value": 12.5, "unit": "%", "label": "FCF margin (TTM)",
                                "sector_relevant": True}}
    s.ttm_from_derived = frozenset({"fcf_margin_ttm"})
    return s


def test_rows_from_base_marks_ttm():
    from company_corpus.financials import DERIVED_INPUT, rows_from_base

    rows = {r["concept"]: r for r in rows_from_base({}, _ttm_marked_summary())
            if r["kind"] == "derived_ttm"}
    assert rows["fcf_margin_ttm"]["derived"] == DERIVED_INPUT
    assert rows["net_margin_ttm"]["derived"] is None


def test_render_summary_html_marks_ttm():
    from company_corpus.financials import render_summary_html

    html = render_summary_html(_ttm_marked_summary())
    assert "12.5% (from derived values)" in html
    assert "15.0% (from derived values)" not in html and "15.0%" in html


def _fiscal_year_change(fy_value=60000, *, filed_q1=False):
    """A fiscal-year change (Deckers, Kyndryl): the 2013-12-31 quarter comes both from the new
    year's ``9M - 6M`` (start 2013-04-01) and from the old year's ``FY - 9M`` (start 2013-01-01).
    With ``fy_value`` 60000 both give 14000. ``filed_q1`` adds the new year's filed Q1 (to
    2013-06-30, inside the 6M): the issuer then has quarterly summaries, the 2013-12-31 one
    dated and accessioned by the picked derivation, and its 6M is hidden."""
    out = [row("capex", "semiannual", "2013-04-01", "2013-09-30", 30000, "2013-11-01", "6M-new"),
           row("capex", "ytd9", "2013-04-01", "2013-12-31", 44000, "2014-02-01", "9M-new"),
           row("capex", "ytd9", "2013-01-01", "2013-09-30", 46000, "2013-11-01", "9M-old"),
           row("capex", "annual", "2013-01-01", "2013-12-31", fy_value, "2014-03-01", "FY-old")]
    if filed_q1:
        out.append(row("capex", "quarterly", "2013-04-01", "2013-06-30", 14500, "2013-08-01",
                       "Q1-new"))
    return out


def test_competing_derivations_with_different_values_give_none():
    """Spec 13 D4: two derivations of one quarter that disagree give no quarter (no row-order
    pick), counted once in ``quarters:ambiguous``."""
    counters = Counter()
    rows = _fiscal_year_change(fy_value=59931)  # 9M - 6M = 14000, FY - 9M = 13931
    out = with_derived_quarters(rows, counters=counters)
    assert "2013-12-31" not in by_end(out)
    assert counters["quarters:ambiguous"] == 1
    assert with_derived_quarters(rows[::-1]) == rows[::-1]


def test_competing_derivations_with_equal_values_give_one():
    """Spec 13 D4: candidates that agree give one row, the first by formula order in PAIRS
    (``9M - 6M`` before ``FY - 9M``), whatever the row order."""
    for rows in (_fiscal_year_change(), _fiscal_year_change()[::-1]):
        counters = Counter()
        (q4,) = derived(with_derived_quarters(rows, counters=counters))
        assert (q4["valid_date"], q4["value"], q4["derived"]) == (
            date(2013, 12, 31), Decimal(14000), FORMULA_Q3)
        assert q4["period_start"] == date(2013, 10, 1)
        assert q4["filing_ref"] == "9M-new"
        assert counters["quarters:ambiguous"] == 0


def _change(six, nine_new, nine_old, fy):
    """A fiscal-year change with explicit inputs: the 2013-12-31 quarter is ``nine_new - six``
    (``9M - 6M``, first by formula order) and ``fy - nine_old`` (``FY - 9M``)."""
    return [row("capex", "semiannual", "2013-04-01", "2013-09-30", six, "2013-11-01", "6M-new"),
            row("capex", "ytd9", "2013-04-01", "2013-12-31", nine_new, "2014-02-01", "9M-new"),
            row("capex", "ytd9", "2013-01-01", "2013-09-30", nine_old, "2013-11-01", "9M-old"),
            row("capex", "annual", "2013-01-01", "2013-12-31", fy, "2014-03-01", "FY-old")]


def test_candidates_within_one_rounding_unit_agree():
    """Inputs in whole millions: 1,040,000,000 and 1,039,000,000 are one unit apart, so agree."""
    counters = Counter()
    rows = _change(30_000_000_000, 31_040_000_000, 40_000_000_000, 41_039_000_000)
    (q4,) = derived(with_derived_quarters(rows, counters=counters))
    assert q4["value"] == Decimal(1_040_000_000) and q4["derived"] == FORMULA_Q3
    assert counters["quarters:agreed_within_rounding"] == 1
    assert counters["quarters:ambiguous"] == 0


def test_candidates_one_unit_beyond_tolerance_are_ambiguous():
    counters = Counter()
    rows = _change(30_000_000, 31_000_000, 40_000_000, 41_002_000)  # inputs in thousands, 2,000 apart
    assert derived(with_derived_quarters(rows, counters=counters)) == []
    assert counters["quarters:ambiguous"] == 1
    assert counters["quarters:agreed_within_rounding"] == 0


def test_difference_exactly_at_tolerance_agrees():
    counters = Counter()
    rows = _change(30_000_000, 31_000_000, 40_000_000, 41_001_000)  # thousands, exactly 1,000
    (q4,) = derived(with_derived_quarters(rows, counters=counters))
    assert q4["value"] == Decimal(1_000_000)
    assert counters["quarters:agreed_within_rounding"] == 1


def test_non_integral_input_gives_unit_one():
    """Spread exactly 1,000 (1,000,000 vs 1,001,000), inputs otherwise in thousands: a .5 input
    makes the unit 1, so they are ambiguous (at unit 1,000 they would agree)."""
    counters = Counter()
    rows = _change(Decimal("30000000.5"), Decimal("31000000.5"), 40_000_000, 41_001_000)
    assert _rounding_unit([Decimal("1000000.5")]) == 1
    assert derived(with_derived_quarters(rows, counters=counters)) == []
    assert counters["quarters:ambiguous"] == 1


def test_rounding_unit_capped_at_a_million():
    assert _rounding_unit([5_000_000_000, 2_000_000_000]) == 1_000_000
    assert _rounding_unit([1_234]) == 1
    assert _rounding_unit([12_000]) == 1_000


def test_three_candidates_two_agree_one_far_is_ambiguous():
    """The spread is measured over every candidate, not between pairs."""
    counters = Counter()
    # candidates of the 2013-12-31 quarter: 9M-new - 6M = 14,000 (start 04-01), FY - 9M-old =
    # 14,000 (start 01-01), and a third from another entity-wide pair 17,000 (9M-alt - 6M-alt)
    rows = _change(30_000, 44_000, 46_000, 60_000)
    rows.append(row("capex", "semiannual", "2013-04-01", "2013-09-30", 27_000, "2013-11-02",
                    "6M-alt", unit="USD"))
    out = with_derived_quarters(rows, counters=counters)
    assert "2013-12-31" not in by_end(out)
    assert counters["quarters:ambiguous"] == 1


def _sorted_by_quarter_key(rows):
    from company_corpus.concepts.quarters import _quarter_key

    return sorted(rows, key=lambda r: (_quarter_key(r), r["frequency"], r["unit"],
                                       r.get("period_start") or date.min, str(r["value"]),
                                       str(r.get("filing_ref"))))


def _summary_snapshot(rows):
    from company_corpus.concepts.store_summaries import summaries_from_rows

    return sorted((s.period_end, s.frequency, s.publication_date, s.accession, s.values)
                  for s in summaries_from_rows(rows, company="X"))


def test_output_independent_of_row_order():
    """Spec 13 D4: the derived quarters, the hidden 6-month ends and the summaries do not depend
    on the input row order."""
    import random

    rng = random.Random(0)
    cases = [ytd_year() + ytd_year("revenue"), _fiscal_year_change(),
             _fiscal_year_change(fy_value=59931), _fiscal_year_change(filed_q1=True),
             _fiscal_year_change(fy_value=59931, filed_q1=True)]
    for case in cases:
        want = _sorted_by_quarter_key(with_derived_quarters(case))
        hidden = hidden_semiannual(with_derived_quarters(case))
        summaries = _summary_snapshot(case)
        if any(r["filing_ref"] == "Q1-new" for r in case):  # the competing cases bite
            # spec 14 §5.5: no quarter ends 2013-09-30, so the 6M fills a gap and stays visible
            assert hidden == set()
            q4 = [s[:4] for s in summaries if s[:2] == (date(2013, 12, 31), "quarterly")]
            agree = any(r["filing_ref"] == "FY-old" and r["value"] == 60000 for r in case)
            assert q4 == ([(date(2013, 12, 31), "quarterly", date(2014, 2, 1), "9M-new")]
                          if agree else [])
        for _ in range(20):
            rows = list(case)
            rng.shuffle(rows)
            got = with_derived_quarters(rows)
            assert _sorted_by_quarter_key(got) == want
            assert hidden_semiannual(got) == hidden
            assert _summary_snapshot(rows) == summaries


def test_ambiguous_record_carries_both_candidates():
    rows = _fiscal_year_change(fy_value=59931)
    (rec,) = ambiguous_quarters(rows)
    assert AMBIGUOUS == "ambiguous"
    assert [c["formula"] for c in rec["candidates"]] == ["9M - 6M", "FY - 9M"]
    assert [c["value"] for c in rec["candidates"]] == [Decimal(14000), Decimal(13931)]
    assert rec["frequency"] == "quarterly" and rec["valid_date"] == date(2013, 12, 31)
    assert (rec["concept"], rec["unit"], rec["basis"]) == ("capex", "USD", "as_reported")
    for c in rec["candidates"]:
        assert c["period_start"] is not None and len(c["inputs"]) == 2
        for i in c["inputs"]:
            assert set(i) == {"frequency", "period_start", "valid_date", "value", "original_tag",
                              "filing_ref", "source_doc_id", "known_at", "broad_definition"}
    first = rec["candidates"][0]["inputs"]
    assert [i["frequency"] for i in first] == ["ytd9", "semiannual"]
    assert "2013-12-31" not in by_end(with_derived_quarters(rows))


def test_ambiguity_known_at_is_when_two_disagreeing_candidates_are_known():
    (rec,) = ambiguous_quarters(_fiscal_year_change(fy_value=59931))
    # 9M - 6M is known 2014-02-01 (9M-new), FY - 9M on 2014-03-01 (FY-old)
    assert rec["known_at"] == at("2014-03-01")
    assert rec["filing_ref"] == "FY-old" and rec["source_doc_id"] == "doc-FY-old"


def test_ambiguity_appears_only_once_the_disagreeing_input_is_selected():
    rows = _fiscal_year_change(fy_value=59931)
    without = [r for r in rows if r["filing_ref"] != "9M-new"]
    assert ambiguous_quarters(without) == []
    assert "2013-12-31" in by_end(with_derived_quarters(without))
    assert len(ambiguous_quarters(rows)) == 1
    assert "2013-12-31" not in by_end(with_derived_quarters(rows))


def test_agreeing_candidates_give_no_record():
    assert ambiguous_quarters(_fiscal_year_change()) == []


def test_ambiguous_quarters_is_deterministic_and_leaves_its_input_alone():
    """It takes no counters (its phase 1 counts into a throwaway one)."""
    import copy

    rows = _fiscal_year_change(fy_value=59931)
    before = copy.deepcopy(rows)
    assert ambiguous_quarters(rows) == ambiguous_quarters(rows[::-1])
    assert rows == before


def test_ambiguities_return_derived_shaped_candidate_rows():
    from company_corpus.concepts.quarters import _ambiguities
    ((rec, cand_rows, seen),) = _ambiguities(_fiscal_year_change(fy_value=59931),
                                       load_dictionary())
    assert [r["derived"] for r in cand_rows] == ["9M - 6M", "FY - 9M"]
    assert seen is cand_rows[1] and seen["filing_ref"] == rec["filing_ref"] == "FY-old"
    assert all(r["frequency"] == "quarterly" for r in cand_rows)


def test_margin_needing_an_ambiguous_revenue_is_marked():
    s = _summary({"net_income": _v(30000)})
    marks = metrics_from_ambiguous(s, {"revenue": [_v(1000), _v(1200)]})
    assert marks["net_margin"] == ("revenue",)


def test_metric_not_needing_it_is_not_marked():
    s = _summary({"cfo": _v(100), "capex": _v(40)})
    marks = metrics_from_ambiguous(s, {"revenue": [_v(1000), _v(1200)]})
    assert "free_cash_flow" not in marks


def test_metric_missing_another_input_is_not_marked():
    s = _summary({"cfo": _v(100)})
    marks = metrics_from_ambiguous(s, {"revenue": [_v(1000), _v(1200)]})
    assert "net_margin" not in marks


def test_metrics_from_ambiguous_no_alternatives_and_leave_one_out():
    s = _summary({"net_income": _v(30000), "cfo": _v(5)})
    assert metrics_from_ambiguous(s, {}) == {}
    marks = metrics_from_ambiguous(s, {"revenue": [_v(1000)], "capex": [_v(1), _v(2)]})
    assert marks["net_margin"] == ("revenue",)
    assert marks["free_cash_flow"] == ("capex",)


def test_metrics_from_ambiguous_past_the_bound(monkeypatch):
    import company_corpus.financials as financials
    monkeypatch.setattr(financials, "MAX_COMBINATIONS", 1)
    s = _summary({"net_income": _v(30000), "cfo": _v(5)})
    marks = metrics_from_ambiguous(s, {"revenue": [_v(1000), _v(1200)]})
    assert marks["net_margin"] == ("revenue",)
    assert "free_cash_flow" not in marks


# --- final review I1/I2: the combination bound, read from financials, per metric ------------

_MANY = ("revenue", "cfo", "dep_amort", "operating_income", "net_income", "interest_expense",
         "sga_expense", "rnd_expense")


def _many_ambiguous():
    """8 ambiguous concepts at one date, 2 candidates each: 2**8 = 256 > MAX_COMBINATIONS."""
    s = _summary({"gross_profit": _v(400), "capex": _v(40)})
    return s, {c: [_v(1000 + i), _v(1200 + i)] for i, c in enumerate(_MANY)}


def test_past_the_bound_a_metric_points_only_to_the_concepts_it_needs():
    import copy

    import company_corpus.financials as financials

    s, alternatives = _many_ambiguous()
    assert 2 ** len(alternatives) > financials.MAX_COMBINATIONS
    before = (copy.deepcopy(s.values), copy.deepcopy(alternatives))
    marks = metrics_from_ambiguous(s, alternatives)
    assert marks["gross_margin"] == ("revenue",)
    assert marks["fcf_margin"] == ("cfo", "revenue")
    assert marks["ebitda"] == ("dep_amort", "operating_income")
    assert list(marks) == sorted(marks)
    assert (s.values, alternatives) == before


def test_past_the_bound_a_subset_above_the_bound_is_marked_without_trying(monkeypatch):
    import company_corpus.financials as financials

    monkeypatch.setattr(financials, "MAX_COMBINATIONS", 1)
    s = _summary({"capex": _v(40)})
    marks = metrics_from_ambiguous(s, {"cfo": [_v(100), _v(120)],
                                       "revenue": [_v(1000), _v(1200)]})
    assert marks["fcf_margin"] == ("cfo", "revenue")
    assert marks["free_cash_flow"] == ("cfo",)


def test_past_the_bound_a_metric_no_single_concept_holds_points_to_all(monkeypatch):
    """``cash_ratio`` reads ``cash``, else ``cash_and_st_investments``: dropping either one keeps
    it, so none can be isolated and it points to every ambiguous concept, as below the bound."""
    import company_corpus.financials as financials

    monkeypatch.setattr(financials, "MAX_COMBINATIONS", 1)
    s = _summary({"liabilities_current": _v(500)})
    alternatives = {"cash": [_v(100), _v(120)], "cash_and_st_investments": [_v(150), _v(170)]}
    marks = metrics_from_ambiguous(s, alternatives)
    assert marks["cash_ratio"] == ("cash", "cash_and_st_investments")


def test_past_the_bound_a_metric_defined_only_with_a_later_candidate_is_marked(monkeypatch):
    """Past the bound, a metric's inputs are found structurally (placeholders), not from the
    first candidate: a first revenue of 0 gives no margin, the second one does, so the search
    over that metric's subset alone (2 combinations, within the bound) marks it."""
    import copy

    import company_corpus.financials as financials

    monkeypatch.setattr(financials, "MAX_COMBINATIONS", 2)
    s = _summary({"gross_profit": _v(400), "net_income": _v(30)})
    alternatives = {"revenue": [_v(0), _v(1000)], "capex": [_v(1), _v(2)]}
    before = (copy.deepcopy(s.values), copy.deepcopy(alternatives))
    marks = metrics_from_ambiguous(s, alternatives)
    assert marks["gross_margin"] == ("revenue",)
    assert marks["net_margin"] == ("revenue",)
    assert list(marks) == sorted(marks)
    assert (s.values, alternatives) == before


def test_past_the_bound_a_metric_the_placeholder_misses_is_found_by_a_candidate_probe(
        monkeypatch):
    """``total_payout`` divides by ``fcf = cfo - capex``: with ``cfo`` at the 1.0 placeholder and
    a real ``capex`` of 100, ``fcf`` is negative and the metric is absent, but the candidate
    probes (every concept at its i-th candidate) find it, so it is marked (Viatris, F3)."""
    import company_corpus.financials as financials

    monkeypatch.setattr(financials, "MAX_COMBINATIONS", 1)
    s = _summary({"capex": _v(100), "dividends_paid": _v(50), "buybacks": _v(20)})
    marks = metrics_from_ambiguous(s, {"cfo": [_v(5000), _v(6000)]})
    assert marks["total_payout"] == ("cfo",)


def test_past_the_bound_a_metric_impossible_with_all_placeholders_stays_unmarked(monkeypatch):
    """``free_cash_flow`` needs ``cfo``, present nowhere: absent even with every ambiguous
    concept at a placeholder, it is impossible for another reason and is not marked."""
    import company_corpus.financials as financials

    monkeypatch.setattr(financials, "MAX_COMBINATIONS", 1)
    s = _summary({"net_income": _v(30)})
    marks = metrics_from_ambiguous(s, {"revenue": [_v(0), _v(1000)], "capex": [_v(1), _v(2)]})
    assert "free_cash_flow" not in marks


def test_patching_the_bound_in_financials_changes_the_point_in_time_marks(monkeypatch):
    """The bound is read from ``financials`` at call time. No revenue candidate gives a margin:
    below the bound every one is tried and none marks it; past it (the subset ``revenue`` is
    itself past the bound) the metric is marked without trying."""
    import company_corpus.financials as financials

    s = _summary({"net_income": _v(30)})
    alternatives = {"revenue": [_v(0), _v(0)]}
    assert "net_margin" not in metrics_from_ambiguous(s, alternatives)
    monkeypatch.setattr(financials, "MAX_COMBINATIONS", 1)
    assert metrics_from_ambiguous(s, alternatives)["net_margin"] == ("revenue",)


def test_a_chain_first_concept_pairs_its_inputs_under_one_tag_only():
    """sga_expense ranks the SG&A total in a note above a G&A line on the face: a year of the
    total less a year-to-date of the part is no quarter."""
    ga, sga = "us-gaap:GeneralAndAdministrativeExpense", "us-gaap:SellingGeneralAndAdministrativeExpense"
    rows = [row("sga_expense", "quarterly", "2024-01-01", "2024-03-31", 220, "2024-04-25", "Q1",
                original_tag=ga),
            row("sga_expense", "semiannual", "2024-01-01", "2024-06-30", 450, "2024-07-24", "Q2",
                original_tag=ga),
            row("sga_expense", "ytd9", "2024-01-01", "2024-09-30", 680, "2024-10-30", "Q3",
                original_tag=ga),
            row("sga_expense", "annual", "2024-01-01", "2024-12-31", 1768, "2025-02-05", "FY",
                original_tag=sga)]
    counters = Counter()
    out = derived(with_derived_quarters(rows, load_dictionary(), counters=counters))
    assert [(r["valid_date"].isoformat(), r["value"]) for r in out] == [
        ("2024-06-30", 230), ("2024-09-30", 230)]                 # G&A less G&A only
    assert counters["quarters:mixed_tags"] == 1


def test_a_statement_first_concept_still_pairs_across_tags():
    rows = ytd_year()
    rows[-1] = {**rows[-1], "original_tag": "us-gaap:OtherCapexTag"}
    assert len(derived(with_derived_quarters(rows, load_dictionary()))) == 3


# TASK-63: a derived quarter is a broad definition when either input is (the FY from the combined
# IFRS capex line less a 9M from the PP&E-only line mixes the two scopes).
def test_a_derived_quarter_is_broad_when_either_input_is():
    rows = ytd_year(broad_definition=False)
    rows[3]["broad_definition"] = True                # the FY from the broad line
    got = by_end(with_derived_quarters(rows))
    assert got["2024-12-31"]["broad_definition"] is True          # FY - 9M
    assert got["2024-06-30"]["broad_definition"] is False         # 6M - Q1
    assert got["2024-09-30"]["broad_definition"] is False         # 9M - 6M
    rows = ytd_year(broad_definition=False)
    rows[0]["broad_definition"] = True                # the Q1 (earlier input of 6M - Q1)
    assert by_end(with_derived_quarters(rows))["2024-06-30"]["broad_definition"] is True


def test_a_row_without_the_flag_derives_an_unflagged_quarter():
    """Rows written before dictionary 3.1.0 have no ``broad_definition``: read as False."""
    got = by_end(with_derived_quarters(ytd_year()))
    assert all(r["broad_definition"] is False for r in got.values())


def test_the_summary_value_carries_the_broad_flag():
    d = load_dictionary()
    r = row("capex", "annual", "2024-01-01", "2024-12-31", 5, "2025-02-05", "FY",
            broad_definition=True)
    assert _value(r, d, ["us-gaap"])["broad_definition"] is True
    plain = row("capex", "annual", "2024-01-01", "2024-12-31", 5, "2025-02-05", "FY")
    assert _value(plain, d, ["us-gaap"])["broad_definition"] is False


def test_metrics_from_broad_marks_what_moves_without_the_broad_values():
    from company_corpus.concepts.quarters import metrics_from_broad

    s = _summary({"cfo": _v(50000), "capex": {**_v(13186), "broad_definition": True},
                  "revenue": _v(200000), "net_income": _v(30000)})
    marks = metrics_from_broad(s)
    assert {"free_cash_flow", "fcf_margin", "capex_intensity"} <= marks
    assert "net_margin" not in marks and "net_margin" in s.derived
    plain = _summary({"cfo": _v(50000), "capex": _v(13186), "revenue": _v(200000)})
    assert metrics_from_broad(plain) == frozenset()


def test_published_rows_carry_the_broad_flag():
    """Review 1 of the rework, finding 1: the corpus rows (``normalized_rows``) a reader filters."""
    from company_corpus.financials import rows_from_base

    s = _summary({"cfo": _v(50000), "capex": {**_v(13186), "broad_definition": True},
                  "revenue": _v(200000), "net_income": _v(30000)})
    s.ttm = {"fcf_margin_ttm": {"value": 1.0, "unit": "%", "label": "FCF margin TTM"},
             "net_margin_ttm": {"value": 2.0, "unit": "%", "label": "Net margin TTM"}}
    s.ttm_from_broad = frozenset({"fcf_margin_ttm"})
    rows = rows_from_base({}, s)
    rep = {r["concept"]: r for r in rows if r["kind"] == "reported"}
    assert rep["capex"]["broad_definition"] is True and rep["cfo"]["broad_definition"] is False
    met = {r["concept"]: r for r in rows if r["kind"] == "derived"}
    assert met["free_cash_flow"]["broad_definition"] is True
    assert met["net_margin"]["broad_definition"] is False
    ttm = {r["concept"]: r for r in rows if r["kind"] == "derived_ttm"}
    assert ttm["fcf_margin_ttm"]["broad_definition"] is True
    assert ttm["net_margin_ttm"]["broad_definition"] is False


def test_the_html_summary_says_broad_definition():
    from company_corpus.financials import render_summary_html

    s = _summary({"cfo": _v(50000), "capex": {**_v(13186), "broad_definition": True}})
    html = render_summary_html(s)
    assert html.count("(broad definition)") >= 2     # capex and free cash flow
    assert "(broad definition)" not in render_summary_html(
        _summary({"cfo": _v(50000), "capex": _v(13186)}))


def test_an_ambiguity_candidate_input_says_whether_it_is_broad():
    from company_corpus.concepts.quarters import _INPUT_FIELDS

    assert "broad_definition" in _INPUT_FIELDS


def _broad_annual_capex(years):
    """Interims on the PP&E-only line, fiscal years on the broad combined line (review 1 of the
    rework, finding 3)."""
    return [{**r, "broad_definition": r["concept"] == "capex" and r["frequency"] == "annual"}
            for r in _ttm_rows_for(years)]


def test_ttm_resting_on_a_broad_capex_is_marked():
    got = _summaries(_broad_annual_capex((2023, 2024)))
    q1 = got[("2024-03-31", "quarterly")]          # TTM = FY2023 (broad) - Q1 2023 + Q1 2024
    assert q1.values["capex"]["broad_definition"] is False
    assert "fcf_margin_ttm" in q1.ttm and "fcf_margin_ttm" in q1.ttm_from_broad
    assert "net_margin_ttm" in q1.ttm and "net_margin_ttm" not in q1.ttm_from_broad
    q4 = got[("2024-12-31", "quarterly")]          # FY (broad) - 9M (narrow): mixed scopes
    assert q4.values["capex"]["broad_definition"] is True
    plain = _summaries(_ttm_rows_for((2023, 2024)))
    assert all(s.ttm_from_broad == frozenset() for s in plain.values())


def test_the_view_metric_rows_carry_the_broad_flag():
    from company_corpus.concepts.store_summaries import summaries_from_rows
    from company_corpus.concepts.view import KIND_CONCEPT, KIND_METRIC, fundamentals_rows

    rows = _broad_annual_capex((2023, 2024))
    out = fundamentals_rows(rows, summaries_from_rows(rows, company="X"))
    metric = {(r["key"], r["ttm"]): r for r in out if r["kind"] == KIND_METRIC
              and r["period_end"] == date(2024, 3, 31) and r["frequency"] == "quarterly"}
    assert metric[("fcf_margin_ttm", True)]["broad_definition"] is True
    assert metric[("net_margin_ttm", True)]["broad_definition"] is False
    annual = {(r["key"], r["ttm"]): r for r in out if r["kind"] == KIND_METRIC
              and r["period_end"] == date(2024, 12, 31) and r["frequency"] == "annual"}
    assert annual[("free_cash_flow", False)]["broad_definition"] is True
    concepts = [r for r in out if r["kind"] == KIND_CONCEPT]
    assert all(isinstance(r["broad_definition"], bool) for r in concepts)


def test_view_rows_without_the_key_read_false():
    """Review finding 5: filed rows written before 3.1.0 get the key too (False)."""
    from company_corpus.concepts.store_summaries import summaries_from_rows
    from company_corpus.concepts.view import KIND_CONCEPT, fundamentals_rows

    rows = _ttm_rows_for((2024,))
    out = fundamentals_rows(rows, summaries_from_rows(rows, company="X"))
    assert all(r["broad_definition"] is False for r in out if r["kind"] == KIND_CONCEPT)
