"""Spec 13 §6 anti-goal: no existing summary removed or re-dated, no value changed.

``tests/fixtures/concepts/c13_summary_baseline.json`` holds every summary both paths (F1
``build_summaries`` and the store readers' ``summaries_from_rows``) gave on the concept fixtures
before chantier 13. Summaries may only be added. Regenerate it only on purpose:
``.venv/bin/python -m tests.concepts.test_summary_baseline``.
"""
from __future__ import annotations

import json
from datetime import date

from company_corpus.concepts.store_summaries import summaries_from_rows
from company_corpus.concepts.summaries import build_summaries

from .support import SUMMARY_BASELINE, fixture, fixture_names, selected


def _entry(path: str, s) -> dict:
    return {"path": path, "period_end": s.period_end.isoformat(), "frequency": s.frequency,
            "publication_date": s.publication_date.isoformat(), "accession": s.accession,
            "values": {k: v["value"] for k, v in s.values.items()}}


def _snapshot(name: str) -> list[dict]:
    """Every summary of one fixture, both paths, as plain JSON values."""
    fx = fixture(name)
    f1 = build_summaries(fx["facts"], company=fx["entityName"], company_current=fx["entityName"],
                         statements=fx["statements"])
    store = summaries_from_rows(selected(name), company=fx["entityName"])
    out = [_entry("f1", s) for s in f1] + [_entry("store", s) for s in store]
    return json.loads(json.dumps(out))  # same number types as the baseline read back


def _key(e: dict) -> tuple[str, str, str]:
    return e["path"], e["period_end"], e["frequency"]


def test_no_existing_summary_removed_or_changed():
    baseline = json.loads(SUMMARY_BASELINE.read_text(encoding="utf-8"))
    # every baseline fixture is still there; a fixture added later is not in the baseline
    assert set(baseline) <= set(fixture_names())
    for name, entries in baseline.items():
        fresh = {_key(e): e for e in _snapshot(name)}
        for e in entries:
            got = fresh.get(_key(e))
            assert got is not None, (name, _key(e))
            assert (got["publication_date"], got["accession"], got["values"]) == (
                e["publication_date"], e["accession"], e["values"]), (name, _key(e))


def test_real_semiannual_then_quarterly_issuer():
    """Spec 13 R2 on real data: General Motors (``general_motors``, trimmed to the chain tags of
    revenue, net income, CFO, capex, assets and equity) reported 2009 in half-years and files
    quarters from 2010. Its 2009 semiannual summaries now exist with metrics; its quarterly years
    have none. 2009-07-09 is not a half-year: it closes the fresh-start predecessor period (old
    GM up to the 2009-07-10 fresh start), a stub the 6-month band catches, accepted (ruling
    T5-3); 2009-12-31 is the successor's first period."""
    fx = fixture("general_motors")
    summaries = build_summaries(fx["facts"], company=fx["entityName"],
                                company_current=fx["entityName"], statements=fx["statements"])
    semi = {s.period_end: s for s in summaries if s.frequency == "semi-annual"}
    assert sorted(semi) == [date(2009, 7, 9), date(2009, 12, 31)]
    for end, s in semi.items():
        assert {k for k, m in s.derived.items() if m.get("value") is not None}, end
    first_quarter = min(s.period_end for s in summaries if s.frequency == "quarterly")
    assert first_quarter == date(2010, 3, 31)
    assert all(end < first_quarter for end in semi)  # none in the quarterly years

if __name__ == "__main__":
    SUMMARY_BASELINE.write_text(json.dumps({n: _snapshot(n) for n in fixture_names()},
                                           indent=1, sort_keys=True) + "\n", encoding="utf-8")
