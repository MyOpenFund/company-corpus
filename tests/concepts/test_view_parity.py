"""Parity of the public view with the MCP's current assembly (spec 13 §7), on every concept
fixture: field by field, except the deliberate changes, each counted."""
from __future__ import annotations

import datetime as dt
from collections import Counter
from zoneinfo import ZoneInfo

import pytest

from company_corpus.concepts.quarters import (FORMULA_Q2, hidden_semiannual,
                                              metrics_from_derived, with_derived_quarters)
from company_corpus.concepts.store_summaries import summaries_from_rows
from company_corpus.concepts.summaries import select_for_f1, with_quarters
from company_corpus.concepts.view import DERIVED_INPUT, KIND_CONCEPT, fundamentals_rows

from .support import fixture, fixture_names, selected

FIXTURE_NAMES = fixture_names()

# --- Oracle: a test-only copy of the MCP's assembly ------------------------------------------
# Copied from myopenfund-mcp src/myopenfund_mcp/companies/tools.py at main a6e53e9:
# `_hidden_semiannual` (lines 88-94) and the `one()` / row-building block of
# companies_fundamentals (~387-466), with frequency=None, no concept or date filter, every
# metric wanted, no origin and no cik/name. The MCP is never imported. The MCP calls
# company-corpus 0.3's `hidden_semiannual` (a 6M end is hidden when any quarterly row ends
# there), copied below as `_mcp_corpus_hidden` (company-corpus 170bb99, concepts/quarters.py).
_DERIVATION_ONLY = frozenset({"ytd9"})
_SUMMARY_FREQUENCY = {"semi-annual": "semiannual"}
FROM_DERIVED = "from derived quarter values"


def _mcp_corpus_hidden(rows) -> set[dt.date]:
    rows = list(rows)
    quarter_ends = {(r["entity_scheme"], r["entity_value"], r["valid_date"])
                    for r in rows if r["frequency"] == "quarterly"}
    return {r["valid_date"] for r in rows if r["frequency"] == "semiannual"
            and (r["entity_scheme"], r["entity_value"], r["valid_date"]) in quarter_ends}


def _mcp_hidden_semiannual(sel, hidden, formula_q2):
    return hidden([r for r in sel if not (r["frequency"] == "quarterly"
                                          and r.get("derived") not in (None, formula_q2))])


def _mcp_assembly(sel: list[dict], summaries) -> list[dict]:
    def keep(day, freq, hidden):
        return freq not in _DERIVATION_ONLY and not (freq == "semiannual" and day in hidden)

    sel = with_derived_quarters(sel)
    hidden = _mcp_hidden_semiannual(sel, _mcp_corpus_hidden, FORMULA_Q2)
    out = [r for r in sel if keep(r["valid_date"], r["frequency"], hidden)]
    rows = []
    first = {(s.period_end, _SUMMARY_FREQUENCY.get(s.frequency, s.frequency)): s
             for s in summaries}
    for r in out:
        formula = r.get("derived")
        period = first.get((r["valid_date"], r["frequency"])) if formula is not None else None
        rows.append({"period_end": r["valid_date"], "frequency": r["frequency"],
                     "kind": "concept", "key": r["concept"], "value": r["value"],
                     "unit": r["unit"], "original_tag": r["original_tag"],
                     "filing_ref": r["filing_ref"], "source_doc_id": r["source_doc_id"],
                     "known_at": r["known_at"], "location": r["location"],
                     "conflict": r["conflict"], "derived": formula,
                     "period_published": period.publication_date if period else None,
                     "period_accession": (period.accession or None) if period else None,
                     # identity only (not MCP output fields): to match the view's rows
                     "_basis": r["basis"], "_source_code": r["source_code"]})
    for s in summaries:
        freq = _SUMMARY_FREQUENCY.get(s.frequency, s.frequency)
        if s.period_end is None or not keep(s.period_end, freq, hidden):
            continue
        on_derived = metrics_from_derived(s)
        for is_ttm, block in ((False, s.derived), (True, s.ttm)):
            for key, m in block.items():
                if m.get("value") is not None:
                    rows.append({"period_end": s.period_end, "frequency": freq,
                                 "kind": "metric", "key": key, "label": m.get("label"),
                                 "value": m["value"], "unit": m.get("unit"), "ttm": is_ttm,
                                 "sector_relevant": m.get("sector_relevant"),
                                 "derived": FROM_DERIVED if not is_ttm and key in on_derived
                                 else None})
    return rows
# --- end of the oracle -----------------------------------------------------------------------

#: oracle concept field -> view field (the MCP renames; `label` is the MCP's catalog lookup,
#: left to the caller by spec R5, so not compared)
_CONCEPT_FIELDS = {"period_end": "valid_date", "frequency": "frequency", "key": "concept",
                   "value": "value", "unit": "unit", "original_tag": "original_tag",
                   "filing_ref": "filing_ref", "source_doc_id": "source_doc_id",
                   "known_at": "known_at", "location": "location", "conflict": "conflict",
                   "derived": "derived", "period_published": "period_published",
                   "period_accession": "period_accession"}
_METRIC_FIELDS = ("period_end", "frequency", "key", "label", "value", "unit", "ttm",
                  "sector_relevant", "derived")


def _oracle_id(r: dict) -> tuple:
    if r["kind"] == "concept":
        return ("concept", r["key"], r["period_end"], r["frequency"], r["_basis"],
                r["_source_code"], r["unit"])
    return ("metric", r["period_end"], r["frequency"], r["key"], r["ttm"])


def _view_id(r: dict) -> tuple:
    if r["kind"] == KIND_CONCEPT:
        return ("concept", r["concept"], r["valid_date"], r["frequency"], r["basis"],
                r["source_code"], r["unit"])
    return ("metric", r["period_end"], r["frequency"], r["key"], r["ttm"])


def _by_id(rows, ident) -> dict:
    out = {}
    for r in rows:
        assert ident(r) not in out, ident(r)
        out[ident(r)] = r
    return out


def _summaries(name: str, sel: list[dict]):
    return summaries_from_rows(sel, company=name)


def compare(name: str) -> Counter:
    """The allowed differences between the view and the oracle on fixture ``name``, counted;
    any other difference fails."""
    sel = selected(name)
    summaries = _summaries(name, sel)
    oracle = _by_id(_mcp_assembly(sel, summaries), _oracle_id)
    view = _by_id(fundamentals_rows(sel, summaries), _view_id)
    counts = Counter(a=0, b=0, c=0)
    assert not view.keys() - oracle.keys(), sorted(view.keys() - oracle.keys())[:5]
    # (c) R1 widened (ruling T2-2): hidden by company-corpus's rule, not by the MCP's
    quarters = with_quarters(sel)
    widened = hidden_semiannual(quarters) - _mcp_hidden_semiannual(
        quarters, _mcp_corpus_hidden, FORMULA_Q2)
    for ident in oracle.keys() - view.keys():
        r = oracle[ident]
        assert r["kind"] == "concept" and r["frequency"] == "semiannual", ident
        assert r["period_end"] in widened, ident
        counts["c"] += 1
    for ident, o in oracle.items():
        if ident not in view:
            continue
        v = view[ident]
        if o["kind"] == "concept":
            for of, vf in _CONCEPT_FIELDS.items():
                if of.startswith("period_") and of != "period_end" and o["derived"] is None:
                    continue
                assert o[of] == v[vf], (ident, of, o[of], v[vf])
            if o["derived"] is None and (v["period_published"] is not None
                                         or v["period_accession"] is not None):
                assert o["period_published"] is None and o["period_accession"] is None
                counts["a"] += 1
        else:
            for f in _METRIC_FIELDS:
                if f == "derived":
                    continue
                assert o[f] == v[f], (ident, f, o[f], v[f])
            if o["ttm"]:
                assert o["derived"] is None, ident
                if v["derived"] is not None:
                    assert v["derived"] == DERIVED_INPUT, ident
                    counts["b"] += 1
            else:
                want = DERIVED_INPUT if o["derived"] == FROM_DERIVED else None
                assert v["derived"] == want, (ident, o["derived"], v["derived"])
    return counts


def test_fixtures_are_the_29_concept_fixtures():
    # 23 + general_motors (chantier 13 task 5) + applied_materials and bxp (chantier 9 leftovers)
    # + diageo (TASK-62, a filer that changed presentation currency) + rio_tinto and prudential
    # (TASK-63, IFRS same-meaning tags)
    assert len(FIXTURE_NAMES) == 29


#: TASK-62: the view outputs only the published series (each period in its first-published
#: currency); the MCP assembly copied above predates it and outputs every unit's row, so a filer
#: that changed currency differs from it on purpose (see test_currency_summaries).
CHANGED_CURRENCY = frozenset({"diageo"})


@pytest.mark.parametrize("name", [n for n in FIXTURE_NAMES if n not in CHANGED_CURRENCY])
def test_parity_with_mcp_assembly_on_fixtures(name):
    counts = compare(name)
    print(f"parity {name}: (a) {counts['a']} (b) {counts['b']} (c) {counts['c']}")


_NEW_YORK = ZoneInfo("America/New_York")


def _ny_date(at: dt.datetime) -> dt.date:
    at = at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)
    return at.astimezone(_NEW_YORK).date()


def first_filed(name: str, r: dict) -> dt.date | None:
    """The earliest `filed` date, in the fixture's companyfacts, of the row's tag for its period
    (start and end); None when the tag or the period is not in the fixture (computed rows)."""
    ns, _, tag = (r["original_tag"] or "").partition(":")
    units = fixture(name)["facts"]["facts"].get(ns, {}).get(tag, {}).get("units", {})
    start, end = r["period_start"], r["valid_date"]
    filed = [dt.date.fromisoformat(f["filed"]) for rows in units.values() for f in rows
             if f.get("end") == end.isoformat() and f.get("start") == (start.isoformat() if start else None)]
    return min(filed, default=None)


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_period_published_never_after_first_filing_on_fixtures(name):
    """Review Focus 2: a filed duration row's period was published no later than its first
    filing in the fixture, and not before the period ended. The summaries are dated from the
    fixture's own filings as vintages (the selection alone only holds the latest one)."""
    sel = selected(name)
    fx = fixture(name)
    # Fabricated vintages: one per filed point, at 23:59:59 New York of its filing day (the
    # fixtures carry no acceptance time), under the placeholder issuer "f1" of the selection.
    vintages = [{"valid_date": p.end, "frequency": p.frequency, "original_tag": f"{p.ns}:{p.tag}",
                 "known_at": dt.datetime.combine(p.filed, dt.time(23, 59, 59), _NEW_YORK),
                 "filing_ref": p.accn, "entity_scheme": "cik", "entity_value": "f1"}
                for p in select_for_f1(fx["facts"], fx["statements"]).points]
    checked = 0
    for r in fundamentals_rows(sel, summaries_from_rows(sel, company=name, vintages=vintages)):
        if (r["kind"] != KIND_CONCEPT or r["frequency"] == "instant" or r["derived"] is not None
                or r["period_published"] is None):
            continue
        first = first_filed(name, r)
        if first is None:
            # a legitimate skip only when the tag is not in the fixture (computed rows)
            ns, _, tag = (r["original_tag"] or "").partition(":")
            assert tag not in fx["facts"]["facts"].get(ns, {}), r
            continue
        assert r["valid_date"] <= r["period_published"] <= first, (r, first)
        checked += 1
    assert checked or not sel


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_period_published_never_after_known_at_on_fixtures(name):
    """The no-vintage path of `summaries_from_rows` (public): only the selected, usually latest,
    vintage dates a period, so the bound is weaker than the first filing's (it can be later than
    the real first publication): not before the period ended, not after the row's known_at."""
    sel = selected(name)
    checked = 0
    for r in fundamentals_rows(sel, _summaries(name, sel)):
        if (r["kind"] != KIND_CONCEPT or r["frequency"] == "instant" or r["derived"] is not None
                or r["period_published"] is None):
            continue
        assert r["valid_date"] <= r["period_published"] <= _ny_date(r["known_at"]), r
        checked += 1
    assert checked or not sel
