"""Spec 13 §6 anti-goal: no existing summary removed or re-dated, no value changed.

``tests/fixtures/concepts/c13_summary_baseline.json`` holds every summary both paths (F1
``build_summaries`` and the store readers' ``summaries_from_rows``) gave on the concept fixtures
before chantier 13. Summaries may only be added. Regenerate it only on purpose:
``.venv/bin/python -m tests.concepts.test_summary_baseline``.
"""
from __future__ import annotations

import json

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
    assert sorted(baseline) == fixture_names()
    for name, entries in baseline.items():
        fresh = {_key(e): e for e in _snapshot(name)}
        for e in entries:
            got = fresh.get(_key(e))
            assert got is not None, (name, _key(e))
            assert (got["publication_date"], got["accession"], got["values"]) == (
                e["publication_date"], e["accession"], e["values"]), (name, _key(e))


if __name__ == "__main__":
    SUMMARY_BASELINE.write_text(json.dumps({n: _snapshot(n) for n in fixture_names()},
                                           indent=1, sort_keys=True) + "\n", encoding="utf-8")
