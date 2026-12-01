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
