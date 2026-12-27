from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from company_corpus import cli
from company_corpus.config import Config
from company_corpus.lock import corpus_lock
from company_corpus.open10k import cli as open10k_cli
from company_corpus.storage import Storage

from .conftest import GONE, KEPT, doc
from .test_import import A1, two_files


@pytest.fixture
def go(world, monkeypatch):
    w = world(two_files())
    w.index()
    monkeypatch.setattr(open10k_cli, "Config", lambda **kw: Config(
        open_10k_tokenizer_sha256=w.config.open_10k_tokenizer_sha256, **kw))
    monkeypatch.setattr(cli, "_config", lambda args: w.config)
    monkeypatch.setattr(open10k_cli, "Hub", lambda config: w.hub)

    def call(*argv):
        code = cli.main(["--data-dir", str(w.config.data_dir), "open-10k", *argv])
        runs = Path(os.environ["COMPANY_DATA_DIR"]) / "runs.jsonl"
        return code, json.loads(runs.read_text().splitlines()[-1])
    call.world = w
    return call


def test_a_dry_run_writes_nothing_to_the_corpus(go, capsys):
    w = go.world
    with corpus_lock(w.config, purpose="another run"):  # it must not wait for the lock
        code, run = go("import", "--ciks", f"{GONE},999")
    out = capsys.readouterr().out
    assert code == 0 and run["totals"]["docs_new"] == 3
    assert "to-import=3" in out and "data files to read: 2" in out and "0000000999" in out
    assert not w.config.manifest_dir.exists() and w.downloads() == []


def test_a_clean_import(go, capsys):
    code, run = go("import", "--ciks", GONE, "--write")
    assert (code, run["outcome"], run["totals"]["docs_new"]) == (0, "ok", 3)
    assert run["details"]["open_10k"]["import"]["written"] == 3
    assert run["details"]["open_10k"]["import"]["without_name"] == 3  # --ciks gives no name
    assert " without-name=3 " in capsys.readouterr().out
    assert run["details"]["open_10k"]["plan"]["holes"] == 0
    assert go("import", "--ciks", GONE, "--write")[0] == 0  # nothing left to do is no failure


def test_a_writer_waits_for_nobody(go):
    with corpus_lock(go.world.config, purpose="another run"):
        assert go("import", "--ciks", GONE, "--write")[0] == 1
    assert Storage(go.world.config).load_manifest(GONE) == {}


def test_a_refusal_among_others_is_counted_not_fatal(go):
    w = go.world
    w.set_files([[doc(A1, GONE, ids=[65, 299]), doc("0000000101-05-000002", GONE)]])
    (w.config.open_10k_dir / "files.json").unlink()
    for p in (w.config.open_10k_dir / "index").glob("*"):
        p.unlink()
    w.index()
    code, run = go("import", "--ciks", GONE, "--write")
    assert (code, run["totals"]["docs_new"], run["totals"]["docs_failed"]) == (0, 1, 1)


def test_a_file_that_cannot_be_read_degrades_the_run(go):
    w = go.world
    w.config.max_retries = 0
    del w.session.routes[w.hub.url(w.hub.files()[1].name)]
    code, run = go("import", "--ciks", GONE, "--write")
    assert (code, run["outcome"], run["totals"]["docs_new"]) == (3, "degraded", 1)
    assert "train-00001" in run["local_refusals"]["samples"][0]


def test_a_filing_the_plan_refuses_is_a_failure_once(go, capsys):
    w = go.world
    w.set_files([[doc(A1, KEPT), doc("0000000101-05-000002", GONE)],
                 [doc(A1, KEPT, seq=2, type_="EX-13")]])
    (w.config.open_10k_dir / "files.json").unlink()
    for p in (w.config.open_10k_dir / "index").glob("*"):
        p.unlink()
    w.index()
    trail = w.config.discovery_errors_path
    assert go("import", "--ciks", GONE, "--write")[0] == 0 and not trail.exists()
    code, run = go("import", "--ciks", f"{GONE},{KEPT}", "--write")  # nothing new, one refusal
    assert (code, run["totals"]["docs_failed"]) == (3, 1)
    assert json.loads(trail.read_text())["reason"] == "split_across_files"
    assert run["details"]["open_10k"]["plan"]["refused_before"] == []
    assert "refused by earlier runs" not in capsys.readouterr().out
    before = trail.read_text()
    for ciks in (KEPT, f"{GONE},{KEPT}"):
        code, run = go("import", "--ciks", ciks, "--write")
        assert (code, run["totals"]["docs_failed"]) == (0, 0) and trail.read_text() == before
        assert run["details"]["open_10k"]["import"]["refused"] == {"split_across_files": 1}
        assert run["details"]["open_10k"]["plan"]["refused_before"] == [f"{KEPT}/{A1}"]
        out = capsys.readouterr().out
        assert f"refused: {KEPT} {A1} split_across_files" in out
        assert f"; refused by earlier runs, still missing: 1: {KEPT}/{A1}\n" in out
    go("import", "--ciks", KEPT)  # the plan alone says it too
    assert f"; refused by earlier runs, still missing: 1: {KEPT}/{A1}\n" in capsys.readouterr().out


@pytest.mark.parametrize("years", ["2008-1999", "2006,2010", "99", "", "0000"])
def test_years_that_would_mean_other_years_are_refused(years):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["open-10k", "import", "--ciks", "1", "--years", years])


def test_compare_exits_1_when_the_gate_is_closed(go, tmp_path, capsys):
    code, _ = go("compare", "--against", str(tmp_path / "none"))
    assert code == 1 and "gate: closed (no filing held in both)" in capsys.readouterr().out
    assert (go.world.config.open_10k_dir / "compare" / "compare.json").is_file()


@pytest.mark.parametrize("argv", [["import"], ["import", "--ciks", "1", "--members", "x"],
                                  ["import", "--ciks", "1", "--files", "a"], ["compare"], []])
def test_bad_arguments(argv):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["open-10k", *argv])
