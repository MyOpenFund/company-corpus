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
           "CashFlowsFromUsedInOperatingActivities": "CF"}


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
    return {(s.period_end.year, s.frequency): s for s in out}


def _store(facts):
    vint = producer_rows("0000000001", facts, acceptance={}, manifest_doc_ids=(), config=Config(),
                         now=NOW).rows
    pos = positions_table(_statements(facts)).to_pylist()
    for p in pos:
        p["entity_value"] = "0000000001"
    rows = run_selection(pa.Table.from_pylist(vint), pa.Table.from_pylist(pos, schema=POSITION_SCHEMA))
    return {(s.period_end.year, s.frequency): s
            for s in summaries_from_rows(rows, company="T", vintages=vint)}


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
