"""TASK-62 task 3: the published and latest currency, and the split into series (hand-built rows)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from company_corpus.concepts.currency import (
    Evidence, currency_view, latest_currency, period_currencies, row_currency, split_by_currency)

FY23, FY24 = date(2023, 6, 30), date(2024, 6, 30)


def _row(concept, end, unit, value, filing, known, frequency="annual"):
    return {"concept": concept, "valid_date": end, "frequency": frequency, "unit": unit,
            "value": Decimal(value), "filing_ref": filing,
            "known_at": datetime(*known, tzinfo=timezone.utc)}


def _ev(day, filing, currency):
    return Evidence(day, filing, currency)


def test_row_currency():
    assert row_currency("GBP") == "GBP" and row_currency("USD/shares") == "USD"
    assert row_currency("shares") is None and row_currency("pure") is None


def test_each_period_takes_the_currency_of_its_first_filing():
    ev = {(FY23, "annual"): [_ev(date(2023, 8, 1), "A", "GBP"), _ev(date(2024, 8, 1), "B", "USD")],
          (FY24, "annual"): [_ev(date(2024, 8, 1), "B", "USD")]}
    cur = period_currencies([(FY23, "annual"), (FY24, "annual")], ev)
    assert cur == {(FY23, "annual"): "GBP", (FY24, "annual"): "USD"}
    assert latest_currency(cur) == "USD"


def test_balances_decide_only_without_a_flow_and_rows_without_any_evidence():
    ev = {(FY23, "instant"): [_ev(date(2023, 8, 1), "A", "EUR")]}
    rows = [_row("revenue", FY24, "USD", 1, "B", (2024, 8, 1))]
    cur = period_currencies([(FY23, "annual"), (FY24, "annual")], ev, rows)
    assert cur == {(FY23, "annual"): "EUR", (FY24, "annual"): "USD"}


def test_an_isolated_filing_currency_is_held_back():
    """EUR, USD, EUR: the USD filing is a convenience translation that won its vote."""
    q = [date(2024, 3, 31), date(2024, 6, 30), date(2024, 9, 30)]
    ev = {(q[0], "quarterly"): [_ev(date(2024, 5, 1), "A", "EUR")],
          (q[1], "quarterly"): [_ev(date(2024, 8, 1), "B", "USD"), _ev(date(2024, 11, 1), "C", "EUR")],
          (q[2], "quarterly"): [_ev(date(2024, 11, 1), "C", "EUR")]}
    periods = [(e, "quarterly") for e in q]
    assert period_currencies(periods, ev)[(q[1], "quarterly")] == "EUR"
    assert period_currencies(periods, ev, hold_back_isolated=False)[(q[1], "quarterly")] == "USD"


def test_a_lasting_change_and_a_change_back_are_both_kept():
    """EUR, USD, USD, EUR, EUR: two real changes, nothing held back."""
    ends = [date(2020 + i, 12, 31) for i in range(5)]
    units = ["EUR", "USD", "USD", "EUR", "EUR"]
    ev = {(e, "annual"): [_ev(date(e.year + 1, 3, 1), f"F{i}", u)]
          for i, (e, u) in enumerate(zip(ends, units))}
    cur = period_currencies([(e, "annual") for e in ends], ev)
    assert [cur[(e, "annual")] for e in ends] == units and latest_currency(cur) == "EUR"


def test_the_split_keeps_first_published_values_and_the_filer_restated_ones():
    rows = [_row("revenue", FY23, "GBP", 100, "A", (2023, 8, 1)),
            _row("revenue", FY23, "USD", 130, "B", (2024, 8, 1)),     # restated comparative
            _row("assets", FY23, "GBP", 500, "A", (2023, 8, 1), "instant"),
            _row("assets", FY23, "USD", 650, "B", (2024, 8, 1), "instant"),
            _row("revenue", FY24, "USD", 140, "B", (2024, 8, 1)),
            _row("shares_outstanding", FY23, "shares", 7, "A", (2023, 8, 1), "instant"),
            _row("capex", FY23, "USD", 9, "B", (2024, 8, 1))]           # only ever in USD
    cur = {(FY23, "annual"): "GBP", (FY24, "annual"): "USD"}
    s = split_by_currency(rows, cur)
    pub = sorted((r["concept"], str(r["valid_date"]), r["unit"]) for r in s.published)
    assert pub == [("assets", "2023-06-30", "GBP"), ("revenue", "2023-06-30", "GBP"),
                   ("revenue", "2024-06-30", "USD"), ("shares_outstanding", "2023-06-30", "shares")]
    res = sorted((r["concept"], r["unit"]) for r in s.restated)
    assert res == [("assets", "USD"), ("capex", "USD"), ("revenue", "USD"),
                   ("shares_outstanding", "shares")]
    assert s.dropped == {(FY23, "annual"): ("capex",)} and s.latest == "USD"


def test_a_single_currency_issuer_has_no_restated_rows():
    rows = [_row("revenue", FY23, "USD", 100, "A", (2023, 8, 1)),
            _row("revenue", FY24, "USD", 110, "B", (2024, 8, 1))]
    s = split_by_currency(rows, {(FY23, "annual"): "USD", (FY24, "annual"): "USD"})
    assert s.published == rows and s.restated == [] and s.dropped == {}


def test_a_currency_view_holds_one_currency_and_the_unitless_rows():
    rows = [_row("revenue", FY23, "GBP", 1, "A", (2023, 8, 1)),
            _row("revenue", FY23, "USD", 2, "B", (2024, 8, 1)),
            _row("shares_outstanding", FY23, "shares", 7, "A", (2023, 8, 1), "instant")]
    assert [r["unit"] for r in currency_view(rows, "USD")] == ["USD", "shares"]


def test_only_dated_periods_decide_the_latest_currency():
    """A period known only from its rows (a dividend declared before it ended) never decides."""
    later = date(2025, 6, 30)
    rows = [_row("revenue", FY24, "USD", 1, "B", (2024, 8, 1)),
            _row("dividends_per_share", later, "GBP/shares", 1, "C", (2024, 9, 1))]
    cur = {(FY24, "annual"): "USD", (later, "annual"): "GBP"}
    assert split_by_currency(rows, cur).latest == "GBP"
    assert split_by_currency(rows, cur, dated={(FY24, "annual")}).latest == "USD"


def test_each_period_takes_balances_in_its_own_currency():
    """A half-year (EUR) and a quarter (USD) end on one day: each gets its own currency's assets."""
    end = date(2022, 6, 30)
    rows = [_row("assets", end, "EUR", 50, "A", (2022, 8, 1), "instant"),
            _row("assets", end, "USD", 60, "B", (2023, 8, 1), "instant")]
    s = split_by_currency(rows, {(end, "semiannual"): "EUR", (end, "quarterly"): "USD"})
    assert s.instants_in(end, "EUR")["assets"]["value"] == 50
    assert s.instants_in(end, "USD")["assets"]["value"] == 60
