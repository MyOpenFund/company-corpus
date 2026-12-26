"""TASK-62: summaries of a filer that changes presentation currency (spec § Acceptance).

Hand-built companyfacts, F1 and store paths (the store with the producer's own vintages), parity
checked on every case: each period keeps its first-published currency, and the filer's own
restated figures in its latest currency sit in ``restated``."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pyarrow as pa
import pytest

from company_corpus.concepts.selection import run_selection
from company_corpus.concepts.store_summaries import summaries_from_rows
from company_corpus.concepts.summaries import (POSITION_SCHEMA, attach_ttm, build_summaries,
                                               positions_table)
from company_corpus.config import Config
from company_corpus.financials import rows_from_base, render_summary_html
from company_corpus.opendata.fundamentals import fundamentals_rows as producer_rows

from .tables import companyfacts
from .test_store_summaries import _equal_summaries

NOW = datetime(2026, 11, 6, tzinfo=timezone.utc)


def _pt(unit, val, end, accn, filed, *, start=None, form="20-F"):
    p = {"unit": unit, "val": val, "end": end, "accn": accn, "form": form, "filed": filed}
    if start:
        p["start"] = start
    return p


def _year(unit, accn, filed, fy, *, assets, revenue, equity=None, net_income=None, form="20-F"):
    """One annual report's points for fiscal year ``fy`` (calendar year)."""
    s, e = f"{fy}-01-01", f"{fy}-12-31"
    out = {"ifrs-full:Assets": [_pt(unit, assets, e, accn, filed, form=form)],
           "ifrs-full:Revenue": [_pt(unit, revenue, e, accn, filed, start=s, form=form)]}
    if equity is not None:
        out["ifrs-full:EquityAttributableToOwnersOfParent"] = [_pt(unit, equity, e, accn, filed, form=form)]
    if net_income is not None:
        out["ifrs-full:ProfitLossAttributableToOwnersOfParent"] = [_pt(unit, net_income, e, accn, filed, start=s, form=form)]
    return out


def _merge(*parts):
    out: dict[str, list] = {}
    for p in parts:
        for k, v in p.items():
            out.setdefault(k, []).extend(v)
    return companyfacts(out)


_PLACES = {"Assets": "BS", "EquityAttributableToOwnersOfParent": "BS", "Revenue": "IS",
           "ProfitLossAttributableToOwnersOfParent": "IS", "ProfitLoss": "IS",
           "CashFlowsFromUsedInOperatingActivities": "CF", "AdjustedWeightedAverageShares": "IS",
           "DilutedEarningsLossPerShare": "IS"}


def _statements(facts):
    """Every filing's points placed on their statement (what FSDS ``pre.txt`` would say)."""
    out, seen = [], set()
    for ns, tags in facts["facts"].items():
        for tag, body in tags.items():
            for pts in body["units"].values():
                for p in pts:
                    key = (p["accn"], tag)
                    if key in seen or tag not in _PLACES:
                        continue
                    seen.add(key)
                    out.append({"accn": p["accn"], "form": p["form"], "period": "",
                                "filed": p["filed"].replace("-", ""), "accepted": "",
                                "statement": _PLACES[tag], "tag": tag, "version": "ifrs/2024",
                                "plabel": tag, "report": 2, "line": len(out)})
    return out


def _f1(facts):
    st = _statements(facts)
    out = build_summaries(facts, company="T", company_current="T", statements=st)
    attach_ttm(facts, out, statements=st)
    return {_key(s): s for s in out}


def _store(facts):
    vint = producer_rows("0000000001", facts, acceptance={}, manifest_doc_ids=(), config=Config(),
                         now=NOW).rows
    pos = positions_table(_statements(facts)).to_pylist()
    for p in pos:
        p["entity_value"] = "0000000001"
    rows = run_selection(pa.Table.from_pylist(vint), pa.Table.from_pylist(pos, schema=POSITION_SCHEMA))
    return {_key(s): s for s in summaries_from_rows(rows, company="T", vintages=vint)}


def _key(s):
    """(year, frequency); a quarter by its end date (a year has four)."""
    return (s.period_end if s.frequency == "quarterly" else s.period_end.year, s.frequency)


def both(facts):
    """F1 summaries, after checking the store gives the same (restated blocks included)."""
    f1, store = _f1(facts), _store(facts)
    assert f1.keys() == store.keys()
    for k, f in f1.items():
        s = store[k]
        assert s.currency_dropped == f.currency_dropped, k
        assert (s.restated is None) == (f.restated is None), k
        _equal_summaries("case", k, s, f)
        if f.restated is not None:
            _equal_summaries("case", (k, "restated"), s.restated, f.restated)
    return f1


def money(s, key):
    v = s.values.get(key)
    return None if v is None else (v["value"], v["unit"])


A22, A23, A24 = "0000000001-23-000001", "0000000001-24-000001", "0000000001-25-000001"


def test_a_same_currency_restatement_still_wins():
    facts = _merge(_year("EUR", A22, "2023-03-01", 2022, assets=50, revenue=9),
                   _year("EUR", A23, "2024-03-01", 2023, assets=60, revenue=10),
                   _year("EUR", A23, "2024-03-01", 2022, assets=55, revenue=9))   # restated
    s = both(facts)[(2022, "annual")]
    assert money(s, "assets") == (55, "EUR") and s.restated is None and s.currency == "EUR"


def test_a_translated_comparative_is_restated_never_published():
    facts = _merge(_year("EUR", A22, "2023-03-01", 2022, assets=50, revenue=9),
                   _year("USD", A23, "2024-03-01", 2023, assets=70, revenue=12),
                   _year("USD", A23, "2024-03-01", 2022, assets=60, revenue=11))  # comparative
    out = both(facts)
    fy22, fy23 = out[(2022, "annual")], out[(2023, "annual")]
    assert (fy22.currency, money(fy22, "assets"), money(fy22, "revenue")) == \
        ("EUR", (50, "EUR"), (9, "EUR"))
    r = fy22.restated
    assert (r.currency, money(r, "assets"), money(r, "revenue")) == ("USD", (60, "USD"), (11, "USD"))
    assert (r.publication_date, r.accession) == (date(2024, 3, 1), A23)   # never FY2022's date
    assert fy22.publication_date == date(2023, 3, 1) and fy22.accession == A22
    assert fy23.currency == "USD" and fy23.restated is None


def test_a_balance_sheet_only_filed_in_the_old_currency():
    facts = _merge(_year("EUR", A22, "2023-03-01", 2022, assets=50, revenue=9),
                   _year("USD", A23, "2024-03-01", 2023, assets=70, revenue=12),
                   {"ifrs-full:Revenue": [_pt("USD", 11, "2022-12-31", A23, "2024-03-01",
                                              start="2022-01-01")]})
    fy22 = both(facts)[(2022, "annual")]
    assert money(fy22, "assets") == (50, "EUR") and money(fy22, "revenue") == (9, "EUR")
    assert money(fy22.restated, "revenue") == (11, "USD") and "assets" not in fy22.restated.values


def test_a_value_only_filed_in_another_currency_is_listed_as_dropped():
    """FY2022 first published in EUR without revenue; the USD 20-F gives FY2022 revenue."""
    facts = _merge({"ifrs-full:Assets": [_pt("EUR", 50, "2022-12-31", A22, "2023-03-01")],
                    "ifrs-full:CashFlowsFromUsedInOperatingActivities": [
                        _pt("EUR", 3, "2022-12-31", A22, "2023-03-01", start="2022-01-01")]},
                   _year("USD", A23, "2024-03-01", 2023, assets=70, revenue=12),
                   {"ifrs-full:Revenue": [_pt("USD", 11, "2022-12-31", A23, "2024-03-01",
                                              start="2022-01-01")]})
    fy22 = both(facts)[(2022, "annual")]
    assert "revenue" not in fy22.values and fy22.currency_dropped == ("revenue",)
    assert "Only filed in another currency than EUR" in render_summary_html(fy22)


def test_a_convenience_translation_is_dropped_as_today():
    """A USD translation of the latest year's revenue in an EUR filing: not a second currency."""
    facts = _merge(_year("EUR", A22, "2023-03-01", 2022, assets=50, revenue=9, equity=20),
                   {"ifrs-full:Revenue": [_pt("USD", 10, "2022-12-31", A22, "2023-03-01",
                                              start="2022-01-01")]})
    fy22 = both(facts)[(2022, "annual")]
    assert money(fy22, "revenue") == (9, "EUR") and fy22.restated is None
    assert fy22.currency_dropped == ()


def test_an_ambiguous_dating_filing_takes_the_next_settled_currency():
    """FY2022's first filing has as much EUR as USD and no balance sheet to settle it: no money
    is published from it; the next filing (EUR) gives the period its currency."""
    s, e = "2022-01-01", "2022-12-31"
    facts = _merge({"ifrs-full:Revenue": [_pt("EUR", 9, e, A22, "2023-03-01", start=s)],
                    "ifrs-full:ProfitLoss": [_pt("USD", 2, e, A22, "2023-03-01", start=s)]},
                   _year("EUR", A23, "2024-03-01", 2023, assets=60, revenue=10),
                   _year("EUR", A23, "2024-03-01", 2022, assets=55, revenue=9))
    fy22 = both(facts)[(2022, "annual")]
    assert fy22.currency == "EUR" and money(fy22, "revenue") == (9, "EUR")
    # the ambiguous filing published no point at all, so the settled one dates it, as before
    assert (fy22.publication_date, fy22.accession) == (date(2024, 3, 1), A23)


def test_a_filer_that_changes_twice():
    """EUR, then USD for two years, then back to EUR, each change lasting more than one filing."""
    parts, years = [], [(2020, "EUR"), (2021, "USD"), (2022, "USD"), (2023, "EUR"), (2024, "EUR")]
    for fy, unit in years:
        accn = f"0000000001-{fy + 1 - 2000}-000001"
        parts.append(_year(unit, accn, f"{fy + 1}-03-01", fy, assets=fy - 2000, revenue=1))
        if unit == "EUR" and fy == 2023:  # the first EUR report again restates FY2022 in EUR
            parts.append(_year("EUR", accn, f"{fy + 1}-03-01", 2022, assets=99, revenue=1))
    out = both(_merge(*parts))
    assert [out[(fy, "annual")].currency for fy, _ in years] == [u for _, u in years]
    assert money(out[(2022, "annual")], "assets") == (22, "USD")
    assert money(out[(2022, "annual")].restated, "assets") == (99, "EUR")
    assert out[(2021, "annual")].restated is None      # never restated in EUR
    assert out[(2020, "annual")].restated is None      # EUR already


def test_averages_in_the_first_year_after_a_change_use_the_filer_comparative():
    """Q2: FY2023 (USD) averages its assets and equity with the USD comparative of FY2022 the
    filer gave; without such comparatives the average-based TTM ratios stay empty."""
    base = [_year("EUR", A22, "2023-03-01", 2022, assets=50, revenue=9, equity=20, net_income=2),
            _year("USD", A23, "2024-03-01", 2023, assets=70, revenue=12, equity=30, net_income=3)]
    with_cmp = both(_merge(*base, _year("USD", A23, "2024-03-01", 2022, assets=60, revenue=11,
                                        equity=26, net_income=2)))
    fy23 = with_cmp[(2023, "annual")]
    assert fy23.ttm["roe_ttm"]["value"] == pytest.approx(3 / ((30 + 26) / 2) * 100)
    assert fy23.ttm["roa_ttm"]["value"] == pytest.approx(3 / ((70 + 60) / 2) * 100)
    without = both(_merge(*base))[(2023, "annual")]
    assert without.ttm.get("roe_ttm", {}).get("value") is None
    # the old-currency year keeps its own-currency TTM, never mixed
    assert with_cmp[(2022, "annual")].ttm.get("roe_ttm", {}).get("value") is None


def test_f1_rows_and_html_carry_the_restated_block():
    facts = _merge(_year("EUR", A22, "2023-03-01", 2022, assets=50, revenue=9),
                   _year("USD", A23, "2024-03-01", 2023, assets=70, revenue=12),
                   _year("USD", A23, "2024-03-01", 2022, assets=60, revenue=11))
    fy22 = both(facts)[(2022, "annual")]
    base = {"currency": fy22.currency, "publication_date": "2023-03-01", "accession": A22,
            "form": "20-F"}
    rows = rows_from_base(base, fy22)
    kinds = {r["kind"] for r in rows}
    assert {"reported", "restated", "restated_derived"} <= kinds
    restated = [r for r in rows if r["kind"] == "restated"]
    assert {(r["concept"], r["value"], r["currency"], r["accession"], r["publication_date"])
            for r in restated} == {("assets", 60, "USD", A23, "2024-03-01"),
                                   ("revenue", 11, "USD", A23, "2024-03-01")}
    assert all(r["currency"] == "EUR" for r in rows if r["kind"] == "reported")
    html = render_summary_html(fy22)
    assert "Restated by the filer in USD" in html and "not a currency conversion" in html


def test_a_single_currency_issuer_has_no_restated_rows():
    facts = _merge(_year("EUR", A22, "2023-03-01", 2022, assets=50, revenue=9),
                   _year("EUR", A23, "2024-03-01", 2023, assets=60, revenue=10))
    for s in both(facts).values():
        assert s.restated is None and s.currency_dropped == ()
        assert not any(r["kind"].startswith("restated") for r in rows_from_base({}, s))


# --- Diageo: GBP 20-Fs to FY2023, USD from the FY2024 20-F (trimmed real data, diageo.json) ---

def _diageo():
    from .support import fixture

    fx = fixture("diageo")
    out = build_summaries(fx["facts"], company="D", company_current="D", statements=fx["statements"])
    attach_ttm(fx["facts"], out, statements=fx["statements"])
    return {s.period_end.year: s for s in out if s.frequency == "annual"}


def test_diageo_each_year_in_its_first_published_currency():
    y = _diageo()
    for fy, assets, revenue, net in ((2025, 49322, 27964, 2354), (2024, 45474, 27891, 3870)):
        s = y[fy]
        assert s.currency == "USD" and s.restated is None
        assert (money(s, "assets"), money(s, "revenue"), money(s, "net_income")) == (
            (assets * 10**6, "USD"), (revenue * 10**6, "USD"), (net * 10**6, "USD"))
    fy23 = y[2023]
    assert fy23.currency == "GBP" and money(fy23, "assets") == (35621 * 10**6, "GBP")
    assert {v["unit"] for v in fy23.values.values()} <= {"GBP", "GBP/shares", "shares"}
    # per-share values stay in GBP too (before TASK-62 the USD comparative's EPS was published)
    assert money(fy23, "eps_basic") == (1.649, "GBP/shares")


def test_diageo_restated_years_hold_only_what_the_filer_restated():
    y = _diageo()
    r23 = y[2023].restated
    assert r23.currency == "USD" and money(r23, "assets") == (44883 * 10**6, "USD")
    # dated by the first filing with its USD flows (the FY2024 20-F), not by the H1 6-K of
    # 2024-01-30 that only repeats the June balance sheet in USD
    assert (r23.publication_date, r23.accession) == (date(2024, 8, 1), "0000835403-24-000029")
    r21 = y[2021].restated
    assert {k for k, v in r21.values.items() if v["unit"] == "USD"} == {"equity_total"}
    assert y[2020].restated is None


def test_diageo_ttm_never_crosses_the_change():
    y = _diageo()
    # FY2024 (USD) averages with the filer's USD comparative of FY2023, not its GBP figures
    fy24, r23 = y[2024], y[2023].restated
    avg_assets = (money(fy24, "assets")[0] + money(r23, "assets")[0]) / 2
    assert fy24.ttm["roa_ttm"]["value"] == pytest.approx(money(fy24, "net_income")[0] / avg_assets * 100)
    # FY2023 (GBP) keeps its GBP average with FY2022
    fy23, fy22 = y[2023], y[2022]
    avg = (money(fy23, "assets")[0] + money(fy22, "assets")[0]) / 2
    assert fy23.ttm["roa_ttm"]["value"] == pytest.approx(money(fy23, "net_income")[0] / avg * 100)


def test_diageo_view_outputs_the_published_series_and_restated_on_request():
    from company_corpus.concepts.currency import row_currency
    from company_corpus.concepts.view import (KIND_CONCEPT, KIND_RESTATED_CONCEPT,
                                              KIND_RESTATED_METRIC, fundamentals_rows)
    from .test_store_summaries import store_rows, store_summaries

    rows, summaries = store_rows("diageo"), store_summaries("diageo")
    cur = {(s.period_end, s.frequency.replace("-", "")): s.currency for s in summaries}
    view = fundamentals_rows(rows, summaries)
    annual = [r for r in view if r["kind"] == KIND_CONCEPT and r["frequency"] == "annual"]
    assert annual and all(row_currency(r["unit"]) in (None, cur[(r["valid_date"], "annual")])
                          for r in annual)
    assert not any(r["kind"].startswith("restated") for r in view)
    full = fundamentals_rows(rows, summaries, include_restated=True)
    restated = [r for r in full if r["kind"] == KIND_RESTATED_CONCEPT]
    assert restated and {row_currency(r["unit"]) for r in restated} <= {None, "USD"}
    assert any(r["kind"] == KIND_RESTATED_METRIC for r in full)
    assert full[:len(view)] == view


def _flow(unit, val, start, end, accn, filed, form, tag="ifrs-full:Revenue"):
    return {tag: [_pt(unit, val, end, accn, filed, start=start, form=form)]}


def test_a_half_year_hidden_only_by_a_restated_quarter_stays():
    """H1 2022 first published in EUR; the USD filer's 10-Q later gives Q2 2022 as a USD
    comparative. That quarter is in the restated series only, so it hides nothing."""
    facts = _merge(_flow("EUR", 4, "2022-01-01", "2022-06-30", A22, "2022-08-01", "6-K"),
                   {"ifrs-full:Assets": [_pt("EUR", 50, "2022-06-30", A22, "2022-08-01", form="6-K")]},
                   _flow("USD", 3, "2023-04-01", "2023-06-30", A23, "2023-08-01", "10-Q"),
                   _flow("USD", 2, "2022-04-01", "2022-06-30", A23, "2023-08-01", "10-Q"))
    out = both(facts)
    h1 = out[(2022, "semi-annual")]
    assert h1.currency == "EUR" and money(h1, "revenue") == (4, "EUR")
    assert money(h1, "assets") == (50, "EUR")
    # the USD quarter ending that day is a summary of its own, in USD only: never the EUR balances
    q2 = out[(date(2022, 6, 30), "quarterly")]
    assert q2.currency == "USD" and "assets" not in q2.values
    assert {v["unit"] for v in q2.values.values()} <= {"USD", "USD/shares", "shares"}


def test_a_derived_q4_across_the_change_is_dated_in_its_own_currency():
    """FY2022 and its 9M first filed in EUR: the EUR Q4 is FY - 9M dated by the EUR annual
    report. The USD filer restates FY2022 and its 9M later: the USD Q4 is in the restated block,
    dated by the USD filings, never by the old EUR 10-Q."""
    e9, efy, u9, ufy = ("0000000001-22-000009", "0000000001-23-000001",
                        "0000000001-23-000009", "0000000001-24-000001")
    facts = _merge(_flow("EUR", 1, "2022-01-01", "2022-03-31", "0000000001-22-000003", "2022-05-01", "10-Q"),
                   _flow("EUR", 6, "2022-01-01", "2022-09-30", e9, "2022-11-01", "10-Q"),
                   _flow("EUR", 9, "2022-01-01", "2022-12-31", efy, "2023-03-01", "10-K"),
                   _flow("USD", 2, "2023-01-01", "2023-03-31", "0000000001-23-000003", "2023-05-01", "10-Q"),
                   _flow("USD", 7, "2022-01-01", "2022-09-30", u9, "2023-11-01", "10-Q"),
                   _flow("USD", 11, "2022-01-01", "2022-12-31", ufy, "2024-03-01", "10-K"))
    q4 = both(facts)[(date(2022, 12, 31), "quarterly")]
    assert q4.currency == "EUR" and money(q4, "revenue") == (3, "EUR")
    assert (q4.publication_date, q4.accession) == (date(2023, 3, 1), efy)
    r = q4.restated
    assert r.currency == "USD" and money(r, "revenue") == (4, "USD")
    assert r.publication_date >= date(2023, 11, 1)


def test_the_store_path_without_vintages_splits_the_same_way():
    facts = _merge(_year("EUR", A22, "2023-03-01", 2022, assets=50, revenue=9),
                   _year("USD", A23, "2024-03-01", 2023, assets=70, revenue=12),
                   _year("USD", A23, "2024-03-01", 2022, assets=60, revenue=11))
    vint = producer_rows("0000000001", facts, acceptance={}, manifest_doc_ids=(), config=Config(),
                         now=NOW).rows
    pos = positions_table(_statements(facts)).to_pylist()
    for p in pos:
        p["entity_value"] = "0000000001"
    rows = run_selection(pa.Table.from_pylist(vint), pa.Table.from_pylist(pos, schema=POSITION_SCHEMA))
    out = {s.period_end.year: s for s in summaries_from_rows(rows, company="T")}
    assert out[2022].currency == "EUR" and money(out[2022], "assets") == (50, "EUR")
    assert money(out[2022].restated, "assets") == (60, "USD") and out[2023].restated is None


def _quarterly_change():
    """EUR 10-Qs through Q3 2022 (with 9M), the FY2022 10-K in USD (2023-03-01), then USD 10-Qs
    whose comparatives give 2022 quarters and the 9M 2022 in USD later."""
    def q(u, v, s, e, a, f, form="10-Q"):
        return {**_flow(u, v, s, e, a, f, form),
                **_flow(u, v // 4 or 1, s, e, a, f, form,
                        tag="ifrs-full:ProfitLossAttributableToOwnersOfParent")}
    return _merge(
        q("EUR", 10, "2022-01-01", "2022-03-31", "0000000001-22-000003", "2022-05-01"),
        q("EUR", 11, "2022-04-01", "2022-06-30", "0000000001-22-000006", "2022-08-01"),
        q("EUR", 12, "2022-07-01", "2022-09-30", "0000000001-22-000009", "2022-11-01"),
        q("EUR", 33, "2022-01-01", "2022-09-30", "0000000001-22-000009", "2022-11-01"),
        q("USD", 44, "2022-01-01", "2022-12-31", "0000000001-23-000001", "2023-03-01", "10-K"),
        q("USD", 13, "2023-01-01", "2023-03-31", "0000000001-23-000003", "2023-05-01"),
        q("USD", 12, "2022-04-01", "2022-06-30", "0000000001-23-000006", "2023-08-01"),
        q("USD", 13, "2022-07-01", "2022-09-30", "0000000001-23-000009", "2023-11-01"),
        q("USD", 36, "2022-01-01", "2022-09-30", "0000000001-23-000009", "2023-11-01"))


def test_a_derived_quarter_is_dated_by_both_inputs_even_across_series():
    """Q4 2022 = FY (USD, 2023-03-01) - 9M: the USD 9M is first filed 2023-11-01, so the USD Q4
    is not public before then (the EUR 9M sits in the other series and pairs with nothing)."""
    q4 = both(_quarterly_change())[(date(2022, 12, 31), "quarterly")]
    assert q4.currency == "USD" and money(q4, "revenue") == (8, "USD")
    assert (q4.publication_date, q4.accession) == (date(2023, 11, 1), "0000000001-23-000009")


def test_ttm_after_a_change_reads_only_comparatives_known_on_the_day():
    """Q1 2023 (USD, published 2023-05-01): the USD Q2/Q3 2022 comparatives come only in
    August and November 2023, so its TTM has no value; the EUR quarters never mix in."""
    q1 = both(_quarterly_change())[(date(2023, 3, 31), "quarterly")]
    assert q1.currency == "USD" and q1.ttm.get("net_margin_ttm", {}).get("value") is None


def test_the_view_keeps_derived_quarters_around_a_change():
    from company_corpus.concepts.currency import row_currency
    from company_corpus.concepts.view import KIND_CONCEPT, KIND_RESTATED_CONCEPT, fundamentals_rows

    facts = _quarterly_change()
    vint = producer_rows("0000000001", facts, acceptance={}, manifest_doc_ids=(), config=Config(),
                         now=NOW).rows
    pos = positions_table(_statements(facts)).to_pylist()
    for p in pos:
        p["entity_value"] = "0000000001"
    rows = run_selection(pa.Table.from_pylist(vint), pa.Table.from_pylist(pos, schema=POSITION_SCHEMA))
    summaries = summaries_from_rows(rows, company="T", vintages=vint)
    by = {(s.period_end, s.frequency): s for s in summaries}
    view = fundamentals_rows(rows, summaries, include_restated=True)
    q4 = [r for r in view if r["kind"] == KIND_CONCEPT and r["concept"] == "revenue"
          and r["valid_date"] == date(2022, 12, 31) and r["frequency"] == "quarterly"]
    assert [(r["value"], r["unit"]) for r in q4] == [(8, "USD")]
    assert by[(date(2022, 12, 31), "quarterly")].currency == "USD"
    for r in view:
        if r["kind"] == KIND_CONCEPT and r["frequency"] not in ("instant",):
            s = by.get((r["valid_date"], r["frequency"].replace("semiannual", "semi-annual")))
            if s is not None and row_currency(r["unit"]):
                assert row_currency(r["unit"]) == s.currency, r
    q1 = [r for r in view if r["kind"] == KIND_RESTATED_CONCEPT and r["concept"] == "revenue"
          and r["valid_date"] == date(2022, 6, 30)]
    assert [(r["value"], r["unit"]) for r in q1] == [(12, "USD")]


def test_ttm_after_a_change_stays_point_in_time_with_since_year():
    """The F1 CLI passes since_year: the older-currency summaries are not built, yet Q1 2023 must
    still not read the USD comparatives filed later (second review I1)."""
    facts = _quarterly_change()
    st = _statements(facts)
    out = build_summaries(facts, company="T", company_current="T", statements=st, since_year=2023)
    attach_ttm(facts, out, statements=st)
    q1 = next(s for s in out if s.period_end == date(2023, 3, 31))
    assert q1.ttm.get("net_margin_ttm", {}).get("value") is None


def test_ttm_after_a_change_ignores_new_currency_comparatives_filed_later():
    """EUR years and an EUR half-year, then USD: Q2 2023 (published 2023-08-01) must not read the
    USD Q3 and 9M 2022 comparatives first filed 2023-11-01 (second review I2)."""
    def q(u, v, s, e, a, f, form):
        return {**_flow(u, v, s, e, a, f, form),
                **_flow(u, v // 4 or 1, s, e, a, f, form,
                        tag="ifrs-full:ProfitLossAttributableToOwnersOfParent")}
    facts = _merge(
        q("EUR", 40, "2021-01-01", "2021-12-31", "0000000001-22-000001", "2022-03-01", "20-F"),
        q("EUR", 21, "2022-01-01", "2022-06-30", "0000000001-22-000006", "2022-08-01", "6-K"),
        q("USD", 44, "2022-01-01", "2022-12-31", "0000000001-23-000001", "2023-03-01", "10-K"),
        q("USD", 13, "2023-01-01", "2023-03-31", "0000000001-23-000003", "2023-05-01", "10-Q"),
        q("USD", 14, "2023-04-01", "2023-06-30", "0000000001-23-000006", "2023-08-01", "10-Q"),
        q("USD", 12, "2022-04-01", "2022-06-30", "0000000001-23-000006", "2023-08-01", "10-Q"),
        q("USD", 13, "2022-07-01", "2022-09-30", "0000000001-23-000009", "2023-11-01", "10-Q"),
        q("USD", 36, "2022-01-01", "2022-09-30", "0000000001-23-000009", "2023-11-01", "10-Q"))
    q2 = both(facts)[(date(2023, 6, 30), "quarterly")]
    assert q2.currency == "USD" and q2.ttm.get("net_margin_ttm", {}).get("value") is None


A21 = "0000000001-22-000001"


def _shares(accn, filed, fy, *, shares=1000, eps=None, unit="USD"):
    """A report's diluted share count (no currency) and EPS for fiscal year ``fy``."""
    s_, e = f"{fy}-01-01", f"{fy}-12-31"
    out = {"ifrs-full:AdjustedWeightedAverageShares": [
        _pt("shares", shares, e, accn, filed, start=s_)]}
    if eps is not None:
        out["ifrs-full:DilutedEarningsLossPerShare"] = [
            _pt(f"{unit}/shares", eps, e, accn, filed, start=s_)]
    return out


def _held_back_case(*, shares: bool, comparative: bool = True, balances_only: bool = False,
                    eps: bool = True):
    """FY2021 EUR, FY2022 USD (held back), FY2023 EUR with an EUR comparative of FY2022."""
    if balances_only:  # the USD report and the comparative carry FY2022 balances only
        fy22 = {"ifrs-full:Assets": [_pt("USD", 77, "2022-12-31", A22, "2023-03-01")]}
        comp = {"ifrs-full:Assets": [_pt("EUR", 66, "2022-12-31", A23, "2024-03-01")]}
    else:
        fy22 = _year("USD", A22, "2023-03-01", 2022, assets=77, revenue=13)
        comp = _year("EUR", A23, "2024-03-01", 2022, assets=66, revenue=11)
    parts = [_year("EUR", A21, "2022-03-01", 2021, assets=55, revenue=10), fy22,
             _year("EUR", A23, "2024-03-01", 2023, assets=70, revenue=12)]
    if comparative:
        parts.append(comp)
    if shares:  # every real report carries its share count and EPS
        parts += [_shares(A21, "2022-03-01", 2021, eps=1 if eps else None, unit="EUR"),
                  _shares(A22, "2023-03-01", 2022, eps=2 if eps else None, unit="USD"),
                  _shares(A23, "2024-03-01", 2023, eps=3 if eps else None, unit="EUR")]
    return _merge(*parts)


def test_a_held_back_filing_never_dates_the_period_it_does_not_fill():
    """EUR, one USD annual report, EUR again: the guard holds the USD report back, so FY2022
    takes the EUR comparative of the 2024 report. That comparative was first filed on
    2024-03-01, so FY2022 is dated by it, never by the held-back report of 2023-03-01 (a year
    of look-ahead), on both paths (2026-12-23 review, finding 2)."""
    out = both(_held_back_case(shares=False))
    fy22 = out[(2022, "annual")]
    assert (fy22.currency, money(fy22, "assets"), money(fy22, "revenue")) == \
        ("EUR", (66, "EUR"), (11, "EUR"))
    assert (fy22.publication_date, fy22.accession) == (date(2024, 3, 1), A23)
    fy21 = out[(2021, "annual")]
    assert (fy21.publication_date, fy21.accession) == (date(2022, 3, 1), A21)
    assert out[(2023, "annual")].publication_date == date(2024, 3, 1)


@pytest.mark.parametrize("balances_only", [False, True])
def test_a_share_count_in_the_held_back_filing_never_dates_the_period(balances_only):
    """The held-back report also gives FY2022's share count (no currency) and EPS (USD/shares),
    as every real report does: neither dates FY2022, whose money was first filed in EUR on
    2024-03-01 (review of the first fix). With balances only and a share count, the same (an
    EPS there would be the period's only flow money, so the guard would keep its USD)."""
    case = _held_back_case(shares=True, balances_only=balances_only, eps=not balances_only)
    fy22 = both(case)[(2022, "annual")]
    assert fy22.currency == "EUR" and money(fy22, "assets") == (66, "EUR")
    assert (fy22.publication_date, fy22.accession) == (date(2024, 3, 1), A23)


def test_a_held_back_filing_alone_on_its_period_keeps_it():
    """No later filing gives FY2022 (no comparative): the guard has nothing else to take, so
    FY2022 stays as the USD report published it, dated by that report."""
    fy22 = both(_held_back_case(shares=True, comparative=False))[(2022, "annual")]
    assert (fy22.currency, money(fy22, "revenue")) == ("USD", (13, "USD"))
    assert (fy22.publication_date, fy22.accession) == (date(2023, 3, 1), A22)


def test_a_share_count_in_an_unsettled_filing_never_dates_the_period():
    """The ambiguous filing (as much EUR as USD, no balance sheet) also gives the share count:
    it publishes no money for FY2022, so it does not date it either."""
    s, e = "2022-01-01", "2022-12-31"
    facts = _merge({"ifrs-full:Revenue": [_pt("EUR", 9, e, A22, "2023-03-01", start=s)],
                    "ifrs-full:ProfitLoss": [_pt("USD", 2, e, A22, "2023-03-01", start=s)]},
                   _shares(A22, "2023-03-01", 2022),
                   _year("EUR", A23, "2024-03-01", 2023, assets=60, revenue=10),
                   _year("EUR", A23, "2024-03-01", 2022, assets=55, revenue=9),
                   _shares(A23, "2024-03-01", 2023))
    fy22 = both(facts)[(2022, "annual")]
    assert fy22.currency == "EUR" and money(fy22, "revenue") == (9, "EUR")
    assert (fy22.publication_date, fy22.accession) == (date(2024, 3, 1), A23)


def test_a_period_with_only_share_counts_is_still_dated():
    """A period whose only values have no currency keeps its first filing as its date (on each
    path: their currency default for such a period differs, out of scope here)."""
    facts = _merge(_year("EUR", A21, "2022-03-01", 2021, assets=55, revenue=10),
                   _shares(A22, "2023-03-01", 2022))
    for out in (_f1(facts), _store(facts)):
        fy22 = out[(2022, "annual")]
        assert (fy22.publication_date, fy22.accession) == (date(2023, 3, 1), A22)


def test_money_filed_before_the_period_ended_never_decides_who_dates_it():
    """A report filed before FY2022 ended already gives a FY2022 flow (a declared dividend, say);
    the only report after the year end gives FY2022 its share count. The earlier report cannot
    date the period, so the share count does, on both paths (second review of the fix)."""
    s, e = "2022-01-01", "2022-12-31"
    facts = _merge(_year("EUR", A21, "2022-03-01", 2021, assets=55, revenue=10),
                   {"ifrs-full:Revenue": [_pt("EUR", 3, e, A21, "2022-03-01", start=s)]},
                   _shares(A22, "2023-03-01", 2022))
    for out in (_f1(facts), _store(facts)):
        fy22 = out[(2022, "annual")]
        assert (fy22.publication_date, fy22.accession) == (date(2023, 3, 1), A22)
