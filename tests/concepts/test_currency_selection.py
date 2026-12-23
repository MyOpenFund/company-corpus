"""TASK-62 task 1: the selection works per unit (spec 'F1 currency per filing', § Where it lives).

A filer that changes presentation currency files the same tag for one period in two units: the
old one as first published, the new one as a restated comparative. The selection keeps one row
per concept, period and unit, and a translation never flags a restatement of the other unit."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pyarrow as pa
import pytest

from company_corpus.concepts.selection import run_selection
from company_corpus.concepts.summaries import (
    FACT_SCHEMA, POSITION_SCHEMA, facts_table, positions_table, select_for_f1)
from company_corpus.concepts.dictionary import load_dictionary
from company_corpus.concepts.summaries import F1_DURATION_BANDS, F1_FREQUENCIES
from company_corpus.opendata.fundamentals import as_filed_points, flatten_with_namespace, ingest_namespaces
from tests.concepts.support import fixture, fixture_names


def _fact(tag, value, filing, known, *, unit="USD", end="2024-12-31", start=None,
          frequency="instant"):
    return {"entity_scheme": "cik", "entity_value": "1", "original_tag": f"us-gaap:{tag}",
            "period_start": date.fromisoformat(start) if start else None, "frequency": frequency,
            "basis": "consolidated", "value": Decimal(value), "unit": unit, "filing_ref": filing,
            "source_doc_id": None, "known_at": datetime(*known, tzinfo=timezone.utc),
            "valid_date": date.fromisoformat(end), "source_code": "sec"}


def _pos(tag, filing, known, statement="BS", version="us-gaap/2024"):
    return {"entity_scheme": "cik", "entity_value": "1", "filing_ref": filing,
            "statement": statement, "tag": tag, "tag_version": version,
            "known_at": datetime(*known, tzinfo=timezone.utc)}


def _run(facts, positions):
    return run_selection(pa.Table.from_pylist(facts, schema=FACT_SCHEMA),
                         pa.Table.from_pylist(positions, schema=POSITION_SCHEMA))


OLD, NEW = (2025, 2, 1), (2026, 2, 1)
POS = [_pos("Assets", "A", OLD), _pos("Assets", "B", NEW)]


def test_two_units_for_one_tag_and_period_give_two_rows():
    rows = _run([_fact("Assets", 1000, "A", OLD, unit="GBP"),
                 _fact("Assets", 1300, "B", NEW, unit="USD")], POS)
    assets = sorted((r["unit"], r["value"], r["filing_ref"]) for r in rows if r["concept"] == "assets")
    assert assets == [("GBP", 1000, "A"), ("USD", 1300, "B")]


def test_a_translation_never_flags_a_restatement_of_the_other_unit():
    rows = _run([_fact("Assets", 1000, "A", OLD, unit="GBP"),
                 _fact("Assets", 1, "B", NEW, unit="USD")], POS)   # far from 1000: not compared
    assert not any(r["conflict"] for r in rows if r["concept"] == "assets")


def test_a_restatement_in_the_same_unit_still_flags_and_wins():
    rows = _run([_fact("Assets", 1000, "A", OLD, unit="GBP"),
                 _fact("Assets", 1, "B", NEW, unit="GBP")], POS)
    (r,) = [r for r in rows if r["concept"] == "assets"]
    assert r["value"] == 1 and r["conflict"]


def test_a_sum_is_per_unit():
    pos = [_pos(t, f, k) for t in ("UnsecuredDebt", "SecuredDebt") for f, k in (("A", OLD), ("B", NEW))]
    rows = _run([_fact("UnsecuredDebt", 10, "A", OLD, unit="GBP"),
                 _fact("SecuredDebt", 5, "A", OLD, unit="GBP"),
                 _fact("UnsecuredDebt", 13, "B", NEW, unit="USD")], pos)
    sums = sorted((r["unit"], r["value"]) for r in rows if r["concept"] == "debt_components")
    assert sums == [("GBP", 15), ("USD", 13)]


def _keyed(rows):
    def k(r):
        return tuple(str(r[c]) for c in sorted(r))
    return sorted(k(r) for r in rows)


def _translated(name: str, unit: str, factor: str, from_year: int):
    """A real fixture's points plus a fake later filing restating each money point of every period
    in ``unit`` (value x ``factor``), filed after the fixture's last filing."""
    fx = fixture(name)
    d = load_dictionary()
    flat = flatten_with_namespace(fx["facts"], ingest_namespaces(d))
    pts = as_filed_points(flat, F1_DURATION_BANDS, __import__("collections").Counter(), (),
                          dictionary=d, frequencies=F1_FREQUENCIES)
    pts = [p for p in pts if p.filed is not None]
    last = max(p.filed for p in pts)
    extra = [p.__class__(p.tag, p.ns, p.start, p.end, p.frequency, p.value * Decimal(factor), unit,
                         "9999999999-99-000001", p.form, date(last.year + 1, 3, 1))
             for p in pts if p.end.year >= from_year and p.unit not in ("shares",)
             and not p.unit.endswith("/shares")]
    return fx, pts, extra


@pytest.mark.parametrize("name", ["marriott", "astrazeneca", "federal_realty", "otis"])
def test_the_selection_is_the_union_over_units_of_the_selection_of_each_unit(name):
    fx, pts, extra = _translated(name, "XXX", "1.3", 2023)
    positions = positions_table(fx["statements"])
    both = run_selection(facts_table(pts + extra), positions)
    units = {p.unit for p in pts + extra}
    union = [r for u in units for r in run_selection(facts_table([p for p in pts + extra if p.unit == u]),
                                                     positions)]
    assert extra and _keyed(both) == _keyed(union)
    assert {r["unit"] for r in both} >= {"XXX"}


@pytest.mark.parametrize("name", fixture_names())
def test_single_unit_selection_rows_are_unchanged_per_unit(name):
    """Every fixture's selection equals the union over its units: no row moved between units."""
    fx = fixture(name)
    sel = select_for_f1(fx["facts"], fx["statements"])
    units = {p.unit for p in sel.points}
    positions = positions_table(fx["statements"])
    union = [r for u in units for r in run_selection(
        facts_table([p for p in sel.points if p.unit == u]), positions)]
    assert _keyed(sel.rows) == _keyed(union)


@pytest.mark.parametrize("order", [1, -1])
def test_one_value_with_two_starts_keeps_the_earlier_start_whatever_the_row_order(order):
    """Fifth Third's 2018 9M net income is filed twice in one 10-Q, starting 1 and 2 January:
    the fiscal-year start wins, so the FY - 9M quarter pairs (before, the engine's row order
    decided)."""
    rows = [_fact("ProfitLoss", 1737, "A", OLD, end="2018-09-30", start=s, frequency="ytd9")
            for s in ("2018-01-01", "2018-01-02")][::order]
    (r,) = [r for r in _run(rows, [_pos("ProfitLoss", "A", OLD, "IS")])
            if r["concept"] == "net_income_consolidated"]
    assert r["period_start"] == date(2018, 1, 1)
