"""``refetch``: a filing's originals downloaded again from EDGAR, checked against the inventory."""
from __future__ import annotations

import hashlib

import pytest

from company_corpus import cli
from company_corpus.filings_md.refetch import RefetchMismatch, find_record, refetch_sources

from .test_pipeline import (  # noqa: F401
    ACC_1999, ACC_2024, BASE_1999, CIK, FakeFetcher, _latin1_sgml, _routes, _rows, _run, corpus)


def _doc_id(cfg, accession: str) -> str:
    return _rows(cfg)[accession]["doc_id"]


def _converted(corpus):  # noqa: F811
    cfg, storage = corpus
    _run(cfg, storage)
    return cfg, storage


def test_refetch_verifies_sha256(corpus, tmp_path):  # noqa: F811
    cfg, storage = _converted(corpus)
    row = _rows(cfg)[ACC_2024]
    fetcher = FakeFetcher(_routes())
    out = tmp_path / "out"
    paths = refetch_sources(row["doc_id"], config=cfg, fetcher=fetcher, out_dir=out)
    kept = [s for s in row["sources"] if s["kept"] == "markdown"]
    assert sorted(p.name for p in paths) == sorted(s["name"] for s in kept)
    for p in paths:
        expected = next(s["sha256"] for s in kept if s["name"] == p.name)
        assert hashlib.sha256(p.read_bytes()).hexdigest() == expected
    assert fetcher.calls == [s["url"] for s in kept]


def test_refetch_mismatch_raises_and_writes_nothing(corpus, tmp_path):  # noqa: F811
    cfg, storage = _converted(corpus)
    row = _rows(cfg)[ACC_2024]
    primary = next(s for s in row["sources"] if s["kept"] == "markdown")
    routes = _routes()
    routes[primary["url"]] = b"<html><body>changed since</body></html>"
    out = tmp_path / "out"
    with pytest.raises(RefetchMismatch) as raised:
        refetch_sources(row["doc_id"], config=cfg, fetcher=FakeFetcher(routes), out_dir=out)
    assert raised.value.name == primary["name"] and raised.value.expected == primary["sha256"]
    assert not out.exists() or not any(out.iterdir())


def test_refetch_never_writes_under_data_dir(corpus):  # noqa: F811
    cfg, storage = _converted(corpus)
    doc_id = _doc_id(cfg, ACC_2024)
    fetcher = FakeFetcher(_routes())
    with pytest.raises(ValueError, match="inside the corpus data directory"):
        refetch_sources(doc_id, config=cfg, fetcher=fetcher, out_dir=cfg.data_dir / "orig")
    assert fetcher.calls == []


def test_refetch_splits_an_sgml_only_filing(corpus, tmp_path):  # noqa: F811
    cfg, storage = _converted(corpus)
    row = _rows(cfg)[ACC_1999]
    kept = [s for s in row["sources"] if s["kept"] == "markdown"]
    assert kept and all(not s["url"] for s in kept)  # parts of the complete submission
    fetcher = FakeFetcher(_routes())
    paths = refetch_sources(row["doc_id"], config=cfg, fetcher=fetcher, out_dir=tmp_path / "o")
    assert sorted(p.name for p in paths) == sorted(s["name"] for s in kept)
    for p in paths:
        expected = next(s["sha256"] for s in kept if s["name"] == p.name)
        assert hashlib.sha256(p.read_bytes()).hexdigest() == expected
    assert len(fetcher.calls) == 1 and fetcher.calls[0].endswith(f"{ACC_1999}.txt")


def test_refetch_named_document_and_unknown_name(corpus, tmp_path):  # noqa: F811
    cfg, storage = _converted(corpus)
    row = _rows(cfg)[ACC_2024]
    exhibit = next(s for s in row["sources"] if s["kept"] == "markdown" and s["type"].startswith("EX-"))
    paths = refetch_sources(row["doc_id"], config=cfg, fetcher=FakeFetcher(_routes()),
                            out_dir=tmp_path / "o", names=[exhibit["name"]])
    assert [p.name for p in paths] == [exhibit["name"]]
    with pytest.raises(ValueError, match="not in the inventory"):
        refetch_sources(row["doc_id"], config=cfg, fetcher=FakeFetcher(_routes()),
                        out_dir=tmp_path / "o", names=["nope.htm"])


def test_find_record_unknown_doc_id(corpus):  # noqa: F811
    cfg, storage = corpus
    with pytest.raises(LookupError):
        find_record(storage, "0" * 16)


def test_cli_refetch(corpus, tmp_path, monkeypatch, capsys):  # noqa: F811
    cfg, storage = _converted(corpus)
    doc_id = _doc_id(cfg, ACC_2024)
    monkeypatch.setattr(cli, "Fetcher", lambda _cfg: FakeFetcher(_routes()))
    out = tmp_path / "o"
    rc = cli.main(["--data-dir", str(cfg.data_dir), "refetch", "--doc-id", doc_id,
                   "--cik", CIK, "--out", str(out)])
    assert rc == 0
    assert "verified" in capsys.readouterr().out
    assert any(out.iterdir())


def test_refetch_verifies_a_latin1_sgml_part_with_its_meta(corpus, tmp_path):  # noqa: F811
    cfg, storage = corpus
    routes = _routes()
    routes[f"{BASE_1999}/{ACC_1999}.txt"] = _latin1_sgml(meta=True)
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 2
    row = _rows(cfg)[ACC_1999]
    kept = [s for s in row["sources"] if s["kept"] == "markdown"]
    paths = refetch_sources(row["doc_id"], config=cfg, fetcher=FakeFetcher(routes),
                            out_dir=tmp_path / "o")
    assert sorted(p.name for p in paths) == sorted(s["name"] for s in kept)
    primary = next(p for p in paths if p.name == "doc1.txt")
    assert primary.read_bytes() in routes[f"{BASE_1999}/{ACC_1999}.txt"]  # original bytes
    assert b"caf\xe9 cr\xe8me" in primary.read_bytes()
