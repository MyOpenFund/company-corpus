"""One live entry point for the statement positions (TASK-66; spec "company-corpus — Live entry
point", v2): ``statement_positions`` and ``is_sec_down``, and ``issuer_tables`` unchanged."""
import json
import os
from collections import Counter
from pathlib import Path

import pytest

pytest.importorskip("open_data_store")

from company_corpus.live import issuer as live_issuer  # noqa: E402
from company_corpus.live.sec import (  # noqa: E402
    SecHttpError, SecNotFound, SecRefused, SecUnavailable)
from tests.live.test_issuer_tables import (  # noqa: E402
    CIK, K23, K24, NOW, POSITIONS, Q24, FakeSec, _corpus, _live)

GOLDEN = Path(__file__).parent.parent / "fixtures" / "live" / "issuer_tables_golden.json"


def _positions_with(failures: dict):
    """``filing_positions`` serving POSITIONS, raising ``failures[accession]`` where set."""
    def positions(ref, sec, *, counters=None, max_schemas=4):
        if ref.accession in failures:
            raise failures[ref.accession]
        counters["positions:seen"] += 1
        return [dict(r) for r in POSITIONS.get(ref.accession, [])]
    return positions


def _snapshot(t) -> dict:
    return {
        "tables": {name: json.loads(json.dumps(getattr(t, name).to_pylist(), default=str))
                   for name in ("entity_observations", "fundamentals", "filings",
                                "filing_statements")},
        "schemas": {name: str(getattr(t, name).schema)
                    for name in ("entity_observations", "fundamentals", "filings",
                                 "filing_statements")},
        "counters": dict(sorted(t.counters.items())),
        "latest": t.latest_filing.accession if t.latest_filing else None,
    }


CASES = {
    "plain": {},
    "failures": {Q24: SecUnavailable("throttled"), K23: SecHttpError(410, "gone")},
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_issuer_tables_output_is_frozen(config, monkeypatch, case):
    """Frozen on main before the refactor: tables, schemas, counters and latest filing."""
    monkeypatch.setattr(live_issuer, "filing_positions", _positions_with(CASES[case]))
    got = _snapshot(_live(config, FakeSec(_corpus(config))))
    if os.environ.get("WRITE_GOLDEN"):
        stored = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
        stored[case] = got
        GOLDEN.write_text(json.dumps(stored, indent=1, sort_keys=True) + "\n")
    assert got == json.loads(GOLDEN.read_text())[case]
