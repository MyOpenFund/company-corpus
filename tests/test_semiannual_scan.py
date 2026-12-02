"""scripts/semiannual_scan.py fails loudly: an issuer that errors, or a requested CIK without
companyfacts, makes the scan exit non-zero instead of shrinking the corpus silently."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "semiannual_scan", _ROOT / "scripts" / "semiannual_scan.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _issuer(data_dir: Path, cik: str, text: str) -> None:
    path = data_dir / "raw" / cik / "F1" / "companyfacts.json"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")


def _run(tmp_path, *extra):
    out = tmp_path / "scan.json"
    code = _load_script().main(["--data-dir", str(tmp_path / "data"), "--out", str(out), *extra])
    return code, json.loads(out.read_text(encoding="utf-8"))


def test_clean_scan_exits_zero(tmp_path):
    _issuer(tmp_path / "data", "0000000001", json.dumps({"entityName": "A", "facts": {}}))
    code, result = _run(tmp_path)
    assert code == 0
    assert list(result["issuers"]) == ["0000000001"]
    assert result["missing"] == []


def test_an_issuer_error_exits_non_zero(tmp_path, capsys):
    _issuer(tmp_path / "data", "0000000001", json.dumps({"entityName": "A", "facts": {}}))
    _issuer(tmp_path / "data", "0000000002", "{not json")
    code, result = _run(tmp_path)
    assert code == 1
    assert "error" in result["issuers"]["0000000002"]
    assert "(1 errors" in capsys.readouterr().out


def test_a_requested_cik_without_companyfacts_exits_non_zero(tmp_path, capsys):
    _issuer(tmp_path / "data", "0000000001", json.dumps({"entityName": "A", "facts": {}}))
    code, result = _run(tmp_path, "--ciks", "1", "2")
    assert code == 1
    assert list(result["issuers"]) == ["0000000001"]
    assert result["missing"] == ["0000000002"]
    assert "0000000002" in capsys.readouterr().out


# --- chantier 14 point 7: --compare hardening and ambiguity counts ---------------------------

def _entry(end, freq, accession, pub="2024-01-01", **values):
    return {"period_end": end, "frequency": freq, "publication_date": pub,
            "accession": accession, "values": values, "derived": {}, "ttm": {}}


def _scan_of(cik="0000000001", *entries, name="A"):
    return {"issuers": {cik: {"name": name, "summaries": list(entries)}}}


def test_compare_unstable_field_is_a_membership_check():
    mod = _load_script()
    base1 = _scan_of("1", _entry("2024-06-30", "semi-annual", "x", revenue=1))
    base2 = _scan_of("1", _entry("2024-06-30", "semi-annual", "x", revenue=2))
    inside = _scan_of("1", _entry("2024-06-30", "semi-annual", "x", revenue=2))
    outside = _scan_of("1", _entry("2024-06-30", "semi-annual", "x", revenue=3))
    _, failures, unstable = mod.compare(base1, inside, base2)
    assert failures == [] and unstable
    _, failures, _ = mod.compare(base1, outside, base2)
    assert len(failures) == 1 and "revenue" in failures[0]


def test_compare_keeps_duplicate_period_keys_distinct():
    mod = _load_script()
    two = [_entry("2024-06-30", "semi-annual", "acc-1", revenue=1),
           _entry("2024-06-30", "semi-annual", "acc-2", revenue=2)]
    a, b = _scan_of("1", *two), _scan_of("1", *two[::-1])
    assert mod.compare(a, b)[1] == []
    changed = _scan_of("1", two[0], _entry("2024-06-30", "semi-annual", "acc-2", revenue=9))
    failures = mod.compare(a, changed)[1]
    assert len(failures) == 1 and "revenue" in failures[0]
    dropped = _scan_of("1", two[0])
    assert any("removed" in f for f in mod.compare(a, dropped)[1])


def test_compare_issuer_absent_from_first_base_no_keyerror():
    mod = _load_script()
    entry = _entry("2024-06-30", "semi-annual", "x", revenue=1)
    first = {"issuers": {}}
    second, new = _scan_of("1", entry), _scan_of("1", entry)
    report, failures, unstable = mod.compare(first, new, second)
    assert failures == [] and unstable == []
    assert report["base_runs"] == 2


def test_scan_reports_ambiguity_counts(tmp_path):
    from tests.concepts.test_store_summaries import _ambiguous_q4_rows, _facts_of
    facts = {"entityName": "Synthetic", **_facts_of(_ambiguous_q4_rows())}
    _issuer(tmp_path / "data", "0000000001", json.dumps(facts))
    code, result = _run(tmp_path)
    issuer = result["issuers"]["0000000001"]
    assert code == 0, issuer
    assert issuer["ambiguous_records"] == 1
    assert issuer["candidates_per_record"] == {"2": 1}
    gaps = issuer["metric_gap_rows"]
    assert gaps and set(gaps) >= {"net_margin", "net_margin_ttm"}
    assert all(isinstance(n, int) and n > 0 for n in gaps.values())
    assert issuer["agreed_within_rounding"] == 0


def test_scan_counts_a_quarter_recovered_by_the_rounding_tolerance(tmp_path):
    """The fiscal-year change of ``_ambiguous_q4_rows`` with a new 6M of 446: 9M - 6M = 207 and
    FY - 9M = 206, one rounding unit apart, so they agree (no record, one recovered)."""
    from decimal import Decimal

    from tests.concepts.test_store_summaries import _ambiguous_q4_rows, _facts_of
    rows = [{**r, "value": Decimal(446)} if r["frequency"] == "semiannual"
            and r["period_start"].month == 4 else r for r in _ambiguous_q4_rows()]
    facts = {"entityName": "Synthetic", **_facts_of(rows)}
    _issuer(tmp_path / "data", "0000000001", json.dumps(facts))
    code, result = _run(tmp_path)
    issuer = result["issuers"]["0000000001"]
    assert code == 0, issuer
    assert issuer["agreed_within_rounding"] == 1
    assert issuer["ambiguous_records"] == 0
