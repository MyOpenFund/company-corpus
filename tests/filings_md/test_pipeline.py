"""markdown_universe and the filings-markdown command, against a fake EDGAR serving fixtures."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest
import requests

from company_corpus import cli
from company_corpus.config import Config
from company_corpus.filings_md import convert as convert_mod
from company_corpus.filings_md import pipeline as pipeline_mod
from company_corpus.filings_md.pipeline import MarkdownReport, markdown_universe
from company_corpus.lock import corpus_lock
from company_corpus.models import FilingRecord
from company_corpus.storage import Storage
from company_corpus.taxonomy import FormType
from company_corpus.verify import verify

FIX = Path(__file__).parent.parent / "fixtures" / "filings_md"
CIK = "0000320193"
ARCH = "https://www.sec.gov/Archives/edgar/data/320193"
ACC_2024 = "0000320193-24-000123"
ACC_1999 = "0000912057-99-010244"
BASE_2024 = f"{ARCH}/000032019324000123"
BASE_1999 = f"{ARCH}/000091205799010244"
SUBMISSIONS = "https://data.sec.gov/submissions/CIK0000320193.json"
INDEX_2024 = f"{BASE_2024}/{ACC_2024}-index.htm"
INDEX_1999 = f"{BASE_1999}/{ACC_1999}-index.htm"


def _exhibit_html(n: int) -> bytes:
    return (f"<html><body><p>Exhibit number {n} sets out the agreement between the parties "
            f"signed in the year.</p></body></html>").encode()


def _routes() -> dict[str, bytes]:
    from company_corpus.filings_md import parse_index_page

    index_2024 = (FIX / "index_2024.htm").read_bytes()
    routes = {INDEX_2024: index_2024, INDEX_1999: (FIX / "index_1999.htm").read_bytes(),
              f"{BASE_1999}/{ACC_1999}.txt": (FIX / "sgml_1999.txt").read_bytes()}
    rows = parse_index_page(index_2024.decode(), base_url=BASE_2024)
    for i, row in enumerate(rows):
        if row.name == "aapl-20240928.htm":
            routes[row.url] = (FIX / "primary_small.htm").read_bytes()
        elif row.name.endswith(".htm") and row.type.startswith("EX-"):
            routes[row.url] = _exhibit_html(i)
        else:
            routes[row.url] = b"never fetched"
    routes[SUBMISSIONS] = json.dumps({"cik": "320193", "filings": {"recent": {
        "accessionNumber": [ACC_2024, ACC_1999],
        "acceptanceDateTime": ["2024-11-01T20:01:36.000Z", "1999-12-08T05:00:00.000Z"]},
        "files": []}}).encode()
    return routes


class FakeFetcher:
    """Serves bytes by exact URL as real ``requests.Response`` objects; 404 otherwise."""

    def __init__(self, routes: dict[str, bytes]):
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url, **_):
        self.calls.append(url)
        resp = requests.Response()
        resp.url = url
        if url not in self.routes:
            resp.status_code = 404
            raise requests.HTTPError(f"404 for {url}", response=resp)
        resp.status_code = 200
        resp._content = self.routes[url]
        resp.headers["Content-Type"] = ("application/json" if url.endswith(".json")
                                        else "text/html" if url.endswith(".htm") else "text/plain")
        return resp

    def get_text(self, url, **kw):  # pragma: no cover - the pipeline only calls get()
        raise AssertionError("the pipeline counts requests through get()")

    get_json = get_text

    def document_calls(self) -> list[str]:
        return [c for c in self.calls if c != SUBMISSIONS]


def _record(accession: str, filed: date, period: date, sec_form: str = "10-K") -> FilingRecord:
    return FilingRecord(cik=CIK, form_type=FormType.A1, sec_form=sec_form, accession=accession,
                        company="Apple Inc.", filing_date=filed, period_of_report=period,
                        title=f"Apple 10-K {filed.year}")


REC_2024 = (ACC_2024, date(2024, 11, 1), date(2024, 9, 28))
REC_1999 = (ACC_1999, date(1999, 12, 8), date(1999, 9, 25))


@pytest.fixture
def corpus(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    storage = Storage(cfg)
    storage.save_records([_record(*REC_2024), _record(*REC_1999)], dry_run=False)
    return cfg, storage


def _run(cfg, storage, fetcher=None, **kw) -> tuple[MarkdownReport, FakeFetcher]:
    fetcher = fetcher or FakeFetcher(_routes())
    kw.setdefault("dry_run", False)
    rep = markdown_universe([CIK], config=cfg, fetcher=fetcher, storage=storage,
                            run_id="r1", **kw)
    return rep, fetcher


def _rows(cfg) -> dict[str, dict]:
    path = cfg.manifest_file(CIK)
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return {r["accession"]: r for r in rows}


def _raw_files(cfg) -> list[Path]:
    return sorted(p for p in (cfg.data_dir / "raw").rglob("*") if p.is_file())


def test_dry_run_counts_would_convert_and_fetches_nothing(corpus):
    cfg, storage = corpus
    before = cfg.manifest_file(CIK).read_text()
    rep, fetcher = _run(cfg, storage, dry_run=True)
    assert fetcher.calls == []
    assert rep.would_convert == 2 and rep.converted == 0 and rep.requests == 0
    assert cfg.manifest_file(CIK).read_text() == before
    assert not (cfg.data_dir / "raw").exists()


def test_write_produces_md_sidecar_and_manifest_row(corpus):
    cfg, storage = corpus
    rep, fetcher = _run(cfg, storage)
    assert rep.converted == 2 and rep.errors == 0 and rep.refused == {}
    rows = _rows(cfg)
    row = rows[ACC_2024]
    rec = storage.load_manifest(CIK)[row["doc_id"]]
    raw_dir = storage.raw_dir_for(rec)
    md = raw_dir / f"{rec.doc_id}.md"
    sidecar_path = raw_dir / f"{rec.doc_id}.sections.json"
    assert md.is_file() and sidecar_path.is_file()
    assert row["local_path"].endswith(".md") and row["local_path"] == rec.markdown_path
    assert row["mime_type"] == "text/markdown"
    assert rec.markdown_sha256 == hashlib.sha256(md.read_bytes()).hexdigest() == row["sha256"]
    assert rec.sections_path == str(sidecar_path.relative_to(cfg.data_dir))
    assert rec.accepted_at == "2024-11-01T16:01:36-04:00"
    sidecar = json.loads(sidecar_path.read_text())
    assert sidecar["accepted_at"] == "2024-11-01T16:01:36-04:00"
    assert sidecar["title"] == ("Apple Inc. 10-K for the period ended 2024-09-28, "
                                "filed 2024-11-01")
    assert sidecar["conversion"]["min_word_ratio"] == cfg.conversion_min_word_ratio
    assert sidecar["sources"][0]["name"] == "aapl-20240928.htm"
    # The original bytes never reach the disk: only .md and .sections.json under raw/.
    files = _raw_files(cfg)
    assert files and all(p.name.endswith((".md", ".sections.json")) for p in files)
    assert not any(p.suffix in (".htm", ".txt", ".html") for p in files)
    # Every HTTP request counted: 2 index pages, 13 documents, 1 complete .txt, 1 JSON.
    assert rep.requests == len(fetcher.calls) == 17
    assert fetcher.calls.count(SUBMISSIONS) == 1  # one call per issuer
    assert rep.bytes_fetched == sum(len(fetcher.routes[u]) for u in fetcher.calls)
    assert rep.markdown_bytes == sum(p.stat().st_size for p in files if p.suffix == ".md")


def test_sources_inventory_lists_every_index_row(corpus):
    cfg, storage = corpus
    _, fetcher = _run(cfg, storage)
    rec = next(r for r in storage.load_manifest(CIK).values() if r.accession == ACC_2024)
    by_name = {s["name"]: s for s in rec.sources}
    assert len(rec.sources) == 24
    assert all(set(s) == {"seq", "type", "name", "url", "sha256", "bytes", "kept"}
               for s in rec.sources)
    kept = [s for s in rec.sources if s["kept"] == "markdown"]
    assert len(kept) == 13
    primary = by_name["aapl-20240928.htm"]
    data = fetcher.routes[primary["url"]]
    assert primary["sha256"] == hashlib.sha256(data).hexdigest()
    assert primary["bytes"] == len(data) and primary["seq"] == 1 and primary["type"] == "10-K"
    complete = by_name[f"{ACC_2024}.txt"]
    assert complete == {"seq": 0, "type": "", "name": f"{ACC_2024}.txt",
                        "url": f"{BASE_2024}/{ACC_2024}.txt", "sha256": None,
                        "bytes": 9759333, "kept": "skipped"}
    assert by_name["aapl-20240928.xsd"]["kept"] == "skipped"
    assert by_name["aapl-20240928.xsd"]["sha256"] is None
    assert by_name["aapl-20240928_g1.jpg"]["kept"] == "skipped"
    # Skipped rows are never fetched.
    assert f"{BASE_2024}/{ACC_2024}.txt" not in fetcher.calls
    assert by_name["aapl-20240928.xsd"]["url"] not in fetcher.calls


def test_sgml_only_filing_converted(corpus):
    cfg, storage = corpus
    _, fetcher = _run(cfg, storage)
    assert f"{BASE_1999}/{ACC_1999}.txt" in fetcher.calls
    rec = next(r for r in storage.load_manifest(CIK).values() if r.accession == ACC_1999)
    md = (cfg.data_dir / rec.markdown_path).read_text()
    assert "Annual report body." in md and "Plain text exhibit." in md
    assert md.index("Annual report body.") < md.index("# EX-13 — ANNUAL REPORT TO SHAREHOLDERS")
    assert rec.accepted_at is None  # the 1999 midnight placeholder
    kept = [(s["name"], s["kept"]) for s in rec.sources]
    assert kept == [("doc1.txt", "markdown"), ("ex13.txt", "markdown"),
                    ("doc3.txt", "markdown"), (f"{ACC_1999}.txt", "skipped")]
    ex13 = rec.sources[1]
    assert ex13["sha256"] and ex13["bytes"] and ex13["url"] == "" and ex13["seq"] == 2
    sidecar = json.loads((cfg.data_dir / rec.sections_path).read_text())
    assert [s["name"] for s in sidecar["sections"] if s["kind"] == "exhibit"] == ["EX-13", "EX-27"]


def test_rerun_skips(corpus):
    cfg, storage = corpus
    _run(cfg, storage)
    before = cfg.manifest_file(CIK).read_text()
    rep, fetcher = _run(cfg, storage)
    assert rep.converted == 0 and rep.skipped == 2
    assert fetcher.calls == [] and rep.requests == 0
    assert cfg.manifest_file(CIK).read_text() == before
    dry, fetcher = _run(cfg, storage, dry_run=True)
    assert dry.skipped == 2 and dry.would_convert == 0 and fetcher.calls == []


def test_markdown_that_disagrees_with_its_hash_is_redone(corpus):
    cfg, storage = corpus
    _run(cfg, storage)
    rec = next(r for r in storage.load_manifest(CIK).values() if r.accession == ACC_2024)
    (cfg.data_dir / rec.markdown_path).write_text("tampered")
    rep, _ = _run(cfg, storage)
    assert rep.converted == 1 and rep.skipped == 1
    rec = storage.load_manifest(CIK)[rec.doc_id]
    assert (hashlib.sha256((cfg.data_dir / rec.markdown_path).read_bytes()).hexdigest()
            == rec.markdown_sha256)


def test_crash_between_md_and_manifest_redoes_that_filing(corpus, monkeypatch):
    cfg, storage = corpus
    real_save = Storage.save_records
    calls = {"n": 0}

    def crashing_save(self, records, *, dry_run=True):
        calls["n"] += 1
        if calls["n"] == 2:  # the 1999 filing: its .md is on disk, its row is not saved
            raise OSError("killed between the .md write and the manifest write")
        return real_save(self, records, dry_run=dry_run)

    monkeypatch.setattr(Storage, "save_records", crashing_save)
    with pytest.raises(OSError):
        _run(cfg, storage)
    monkeypatch.setattr(Storage, "save_records", real_save)
    assert _rows(cfg)[ACC_1999].get("markdown_path") is None
    rep, fetcher = _run(cfg, storage)
    assert rep.converted == 1 and rep.skipped == 1
    assert INDEX_1999 in fetcher.calls and INDEX_2024 not in fetcher.calls
    assert verify(cfg) == []
    assert verify(cfg, check_hashes=True) == []


def test_refused_conversion_counted_and_not_written(corpus, monkeypatch):
    cfg, storage = corpus
    before = _rows(cfg)[ACC_2024]
    real = convert_mod.html_to_markdown

    def lossy(html, *, max_html_bytes):
        out = real(html, max_html_bytes=max_html_bytes)
        return out.split("Item 1A.")[0] if b"Acme makes" in html else out

    monkeypatch.setattr(convert_mod, "html_to_markdown", lossy)
    rep, _ = _run(cfg, storage)
    assert rep.refused == {"low_word_ratio": 1}
    assert rep.converted == 1 and rep.errors == 0
    assert _rows(cfg)[ACC_2024] == before
    rec = storage.load_manifest(CIK)[before["doc_id"]]
    assert not (storage.raw_dir_for(rec) / f"{rec.doc_id}.md").exists()
    assert not (storage.raw_dir_for(rec) / f"{rec.doc_id}.sections.json").exists()
    trail = [json.loads(line) for line in cfg.discovery_errors_path.read_text().splitlines()]
    assert [(t["context"], t["status"], t["reason"]) for t in trail] == [
        (rec.doc_id, "refused", "low_word_ratio")]


def test_config_thresholds_reach_conversion_and_sidecar(tmp_path):
    cfg = Config(data_dir=tmp_path / "d", conversion_min_word_ratio=0.5)
    storage = Storage(cfg)
    storage.save_records([_record(*REC_2024)], dry_run=False)
    _run(cfg, storage)
    rec = next(iter(storage.load_manifest(CIK).values()))
    sidecar = json.loads((cfg.data_dir / rec.sections_path).read_text())
    assert sidecar["conversion"]["min_word_ratio"] == 0.5

    small = Config(data_dir=tmp_path / "e", max_html_bytes=500)  # primary_small.htm is 740 B
    storage = Storage(small)
    storage.save_records([_record(*REC_2024)], dry_run=False)
    rep, _ = _run(small, storage)
    assert rep.refused == {"too_large": 1} and rep.converted == 0


def test_config_validates_the_conversion_parameters():
    assert Config().conversion_min_word_ratio == 0.98
    assert Config().max_html_bytes == 20_000_000
    for bad in (0.0, -0.1, 1.5):
        with pytest.raises(ValueError, match="conversion_min_word_ratio"):
            Config(conversion_min_word_ratio=bad)
    for bad in (0, -1):
        with pytest.raises(ValueError, match="max_html_bytes"):
            Config(max_html_bytes=bad)


def test_lean_path_round_trip_invents_no_primary_hash(corpus):
    cfg, storage = corpus
    _run(cfg, storage)
    loaded = storage.load_manifest(CIK)
    for rec in loaded.values():
        assert rec.primary_sha256 is None
        assert rec.markdown_path and rec.markdown_sha256
    row = _rows(cfg)[ACC_2024]
    assert "primary_sha256" not in row and row["sha256"] == row["markdown_sha256"]
    for rec in loaded.values():  # a later writer re-saving the loaded records
        rec.title = rec.title + " (edited)"
    storage.save_records(loaded.values(), dry_run=False)
    for rec in storage.load_manifest(CIK).values():
        assert rec.primary_sha256 is None
        assert rec.markdown_sha256 == loaded[rec.doc_id].markdown_sha256


def test_primary_falls_back_when_no_row_has_the_form(tmp_path):
    cfg = Config(data_dir=tmp_path / "d")
    storage = Storage(cfg)
    storage.save_records([_record(*REC_2024, sec_form="10-K405")], dry_run=False)
    rep, _ = _run(cfg, storage)
    assert rep.converted == 1
    rec = next(iter(storage.load_manifest(CIK).values()))
    sidecar = json.loads((cfg.data_dir / rec.sections_path).read_text())
    assert sidecar["sources"][0]["name"] == "aapl-20240928.htm"  # lowest sequence first
    assert sidecar["form"] == "10-K405"
    assert sidecar["title"].startswith("Apple Inc. 10-K405 for the period ended")


def test_no_text_document_is_refused_no_primary(tmp_path):
    cfg = Config(data_dir=tmp_path / "d")
    storage = Storage(cfg)
    storage.save_records([_record(*REC_2024)], dry_run=False)
    routes = _routes()
    routes[INDEX_2024] = (FIX / "index_xml_only.htm").read_bytes()
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.refused == {"no_primary": 1} and rep.converted == 0 and rep.errors == 0
    assert not (cfg.data_dir / "raw").exists()


def test_fetch_error_is_counted_and_the_run_goes_on(corpus):
    cfg, storage = corpus
    routes = _routes()
    del routes[INDEX_2024]
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.errors == 1 and rep.converted == 1
    assert rep.error_items[0]["url"] == INDEX_2024
    assert "404" in rep.error_items[0]["error"]
    assert rep.requests == 4  # failed index (counted) + JSON + 1999 index + its .txt


def test_limit_caps_the_filings_fetched(corpus):
    cfg, storage = corpus
    rep, _ = _run(cfg, storage, limit=1)
    assert rep.converted == 1
    rep, _ = _run(cfg, storage, limit=1)
    assert rep.converted == 1 and rep.skipped == 1
    dry, _ = _run(cfg, storage, dry_run=True, limit=0)
    assert dry.would_convert == 0 and dry.skipped == 2


def test_year_and_scope_selection(corpus):
    cfg, storage = corpus
    rep, fetcher = _run(cfg, storage, year_min=2000)
    assert rep.converted == 1 and INDEX_1999 not in fetcher.calls
    rep, _ = _run(cfg, storage, scope=(FormType.A2,), dry_run=True)
    assert rep.would_convert == 0 and rep.skipped == 0


# ---- CLI ----

def _cli(tmp_path, *extra):
    return cli.main(["--data-dir", str(tmp_path / "data"), "filings-markdown",
                     "--ciks", "320193", *extra])


def test_cli_dry_run_prints_the_summary(corpus, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COMPANY_DATA_DIR", str(tmp_path / "data"))
    rc = _cli(tmp_path)
    out = capsys.readouterr().out
    assert rc == 0
    assert ("filings-markdown [DRY-RUN (nothing written)] — converted=0 skipped=0 "
            "would-convert=2 refused=0 errors=0 requests=0 fetched=0B markdown=0B") in out
    report = json.loads((tmp_path / "data" / "runs.jsonl").read_text().splitlines()[-1])
    assert report["command"] == "filings-markdown"
    assert report["totals"]["docs_new"] == 2


def test_cli_write_uses_the_fetcher_and_reports(corpus, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COMPANY_DATA_DIR", str(tmp_path / "data"))
    fake = FakeFetcher(_routes())
    monkeypatch.setattr(pipeline_mod, "Fetcher", lambda config: fake)
    rc = _cli(tmp_path, "--write", "--forms", "A1", "--years", "2024-2024")
    out = capsys.readouterr().out
    assert rc == 0
    assert "filings-markdown [WROTE] — converted=1 skipped=0 would-convert=0 refused=0 " \
           "errors=0 requests=15 " in out
    report = json.loads((tmp_path / "data" / "runs.jsonl").read_text().splitlines()[-1])
    assert report["outcome"] == "ok" and report["totals"]["docs_new"] == 1


def test_lock_refuses_second_writer(corpus, tmp_path, monkeypatch, capsys):
    cfg, _ = corpus
    monkeypatch.setenv("COMPANY_DATA_DIR", str(tmp_path / "data"))
    with corpus_lock(cfg, purpose="download"):
        rc = _cli(tmp_path, "--write")
    assert rc == 1
    assert "error:" in capsys.readouterr().err
    report = json.loads((tmp_path / "data" / "runs.jsonl").read_text().splitlines()[-1])
    assert report["outcome"] == "failed" and "lock" in report["fatal"].lower()
    assert not (cfg.data_dir / "raw").exists()


def test_verify_checks_the_markdown_pointers_and_hash(corpus):
    cfg, storage = corpus
    _run(cfg, storage)
    rec = next(r for r in storage.load_manifest(CIK).values() if r.accession == ACC_2024)
    (cfg.data_dir / rec.markdown_path).write_text("tampered")
    assert verify(cfg) == []  # metadata-only pass: the pointers resolve
    kinds = [f.kind for f in verify(cfg, check_hashes=True)]
    assert kinds == ["markdown-hash-mismatch"]
    (cfg.data_dir / rec.sections_path).unlink()
    assert [f.kind for f in verify(cfg)] == ["missing-artefact"]
    # The sticky merge would carry the stored hash: drop it from the row by hand.
    path = cfg.manifest_file(CIK)
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    for row in rows:
        if row["accession"] == ACC_2024:
            del row["markdown_sha256"]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert "incomplete-record" in [f.kind for f in verify(cfg)]
