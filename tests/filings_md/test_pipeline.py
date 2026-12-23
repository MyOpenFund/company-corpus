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
from company_corpus.live.documents import MAX_HTML_BYTES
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

    thread_safe = True  # its calls list is appended under the GIL: fine for several workers

    def __init__(self, routes: dict[str, bytes], status: dict[str, int] | None = None,
                 types: dict[str, str] | None = None):
        self.routes = routes
        self.status = status or {}  # url -> an HTTP error status served instead
        self.types = types or {}  # url -> Content-Type served (default by suffix)
        self.calls: list[str] = []

    def get(self, url, **_):
        self.calls.append(url)
        resp = requests.Response()
        resp.url = url
        if url in self.status:
            resp.status_code = self.status[url]
            raise requests.HTTPError(f"{resp.status_code} for {url}", response=resp)
        if url not in self.routes:
            resp.status_code = 404
            raise requests.HTTPError(f"404 for {url}", response=resp)
        resp.status_code = 200
        resp._content = self.routes[url]
        resp.headers["Content-Type"] = self.types.get(url) or (
            "application/json" if url.endswith(".json")
            else "text/html" if url.endswith(".htm") else "text/plain")
        # as requests does when it builds a response: ISO-8859-1 for text/* with no charset
        resp.encoding = requests.utils.get_encoding_from_headers(resp.headers)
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
    # The sequential run, request by request (its order is asserted here); several workers:
    # test_concurrency.py.
    kw.setdefault("workers", 1)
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
    assert rec.sections_sha256 == hashlib.sha256(sidecar_path.read_bytes()).hexdigest()
    assert row["sections_sha256"] == rec.sections_sha256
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
    assert all(set(s) == {"seq", "type", "name", "url", "sha256", "bytes", "kept", "reason"}
               for s in rec.sources)
    assert all(s["reason"] is None for s in rec.sources)
    kept = [s for s in rec.sources if s["kept"] == "markdown"]
    assert len(kept) == 13
    primary = by_name["aapl-20240928.htm"]
    data = fetcher.routes[primary["url"]]
    assert primary["sha256"] == hashlib.sha256(data).hexdigest()
    assert primary["bytes"] == len(data) and primary["seq"] == 1 and primary["type"] == "10-K"
    complete = by_name[f"{ACC_2024}.txt"]
    assert complete == {"seq": 0, "type": "", "name": f"{ACC_2024}.txt",
                        "url": f"{BASE_2024}/{ACC_2024}.txt", "sha256": None,
                        "bytes": 9759333, "kept": "skipped", "reason": None}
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
    # The nameless 10-K body is HTML: converted as HTML, no tag left in the Markdown.
    assert "<html" not in md.lower() and "<body" not in md.lower()
    assert "# EX-27" in md and "<ARTICLE> 5" in md  # a plain-text exhibit stays text
    assert md.index("Annual report body.") < md.index("# EX-13 — ANNUAL REPORT TO SHAREHOLDERS")
    assert rec.accepted_at is None  # the 1999 midnight placeholder
    kept = [(s["name"], s["kept"]) for s in rec.sources]
    assert kept == [("doc1.txt", "markdown"), ("ex13.txt", "markdown"),
                    ("doc3.txt", "markdown"), (f"{ACC_1999}.txt", "skipped")]
    complete = rec.sources[-1]  # fetched, so hashed; still not kept
    sgml = fetcher.routes[f"{BASE_1999}/{ACC_1999}.txt"]
    assert complete["sha256"] == hashlib.sha256(sgml).hexdigest()
    assert complete["bytes"] == len(sgml)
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

    def crashing_save(self, records, *, dry_run=True, **kw):
        calls["n"] += 1
        if calls["n"] == 2:  # the 1999 filing: its .md is on disk, its row is not saved
            raise OSError("killed between the .md write and the manifest write")
        return real_save(self, records, dry_run=dry_run, **kw)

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
        return out.split("Acme makes")[0] if b"Acme makes" in html else out  # > 20 words lost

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
    rep, fetcher = _run(small, storage)
    assert rep.refused == {"too_large": 1} and rep.converted == 0
    # Refused from the index Size column: no document downloaded.
    assert fetcher.calls == [SUBMISSIONS, INDEX_2024]


def test_config_validates_the_conversion_parameters():
    assert Config().conversion_min_word_ratio == 0.98
    # The batch admits the 22-26 MB iXBRL 10-Ks of large issuers (AEP, AIG) with margin; the
    # live path (filing_document, the MCP) keeps its 20 MB cap on one request's time and memory.
    assert Config().max_html_bytes == 64_000_000
    assert MAX_HTML_BYTES == 20_000_000
    for bad in (0.0, -0.1, 1.5):
        with pytest.raises(ValueError, match="conversion_min_word_ratio"):
            Config(conversion_min_word_ratio=bad)
    for bad in (0, -1):
        with pytest.raises(ValueError, match="max_html_bytes"):
            Config(max_html_bytes=bad)
    assert Config().filings_md_max_consecutive_errors == 20
    for bad in (0, True, 2.5):
        with pytest.raises(ValueError, match="filings_md_max_consecutive_errors"):
            Config(filings_md_max_consecutive_errors=bad)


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
    with pytest.raises(ValueError, match="limit"):
        _run(cfg, storage, limit=-1)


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
            "would-convert=2 refused=0 errors=0 no-items=0 left-by-limit=0 empty-manifests=0 "
            "requests=0 fetched=0B "
            "markdown=0B") in out
    report = json.loads((tmp_path / "data" / "runs.jsonl").read_text().splitlines()[-1])
    assert report["command"] == "filings-markdown"
    assert report["totals"]["docs_new"] == 2


def test_cli_write_uses_the_fetcher_and_reports(corpus, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COMPANY_DATA_DIR", str(tmp_path / "data"))
    fake = FakeFetcher(_routes())
    monkeypatch.setattr(pipeline_mod, "Fetcher", lambda config, **_: fake)
    rc = _cli(tmp_path, "--write", "--forms", "A1", "--years", "2024-2024")
    out = capsys.readouterr().out
    assert rc == 0
    assert "filings-markdown [WROTE] — converted=1 skipped=0 would-convert=0 refused=0 " \
           "errors=0 no-items=0 left-by-limit=0 empty-manifests=0 requests=15 " in out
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


# ---- fix round 1 ----

def _exhibit_url(name="a10-kexhibit4109282024.htm"):
    return f"{BASE_2024}/{name}"


def _only_2024(tmp_path, **cfg_kw):
    cfg = Config(data_dir=tmp_path / "d", **cfg_kw)
    storage = Storage(cfg)
    storage.save_records([_record(*REC_2024)], dry_run=False)
    return cfg, storage


def test_empty_exhibit_is_skipped_not_a_refusal(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    routes = _routes()
    routes[_exhibit_url()] = b"<html><body>   </body></html>"
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1 and rep.refused == {}
    rec = next(iter(storage.load_manifest(CIK).values()))
    entry = next(s for s in rec.sources if s["name"] == "a10-kexhibit4109282024.htm")
    assert entry["kept"] == "skipped" and entry["reason"] == "empty"
    assert entry["sha256"] == hashlib.sha256(routes[_exhibit_url()]).hexdigest()
    sidecar = json.loads((cfg.data_dir / rec.sections_path).read_text())
    assert "a10-kexhibit4109282024.htm" not in [s["name"] for s in sidecar["sources"]]
    assert "EX-4.1" not in [s["name"] for s in sidecar["sections"]]


def test_empty_primary_still_refuses_the_filing(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    routes = _routes()
    routes[_exhibit_url("aapl-20240928.htm")] = b"<html><body></body></html>"
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.refused == {"empty": 1} and rep.converted == 0


def test_damaged_sidecar_is_redone(corpus):
    cfg, storage = corpus
    _run(cfg, storage)
    rec = next(r for r in storage.load_manifest(CIK).values() if r.accession == ACC_2024)
    (cfg.data_dir / rec.sections_path).write_text("")  # a freeze truncated it
    assert [f.kind for f in verify(cfg, check_hashes=True)] == ["sections-hash-mismatch"]
    rep, _ = _run(cfg, storage)
    assert rep.converted == 1 and rep.skipped == 1
    assert verify(cfg, check_hashes=True) == []


def test_accession_absent_from_submissions_json_is_an_error(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    routes = _routes()
    routes[SUBMISSIONS] = json.dumps({"filings": {"recent": {
        "accessionNumber": ["0000320193-24-000999"], "acceptanceDateTime": [""]},
        "files": []}}).encode()
    fetcher = FakeFetcher(routes)
    rep, _ = _run(cfg, storage, fetcher=fetcher)
    assert rep.errors == 1 and rep.converted == 0
    assert ACC_2024 in rep.error_items[0]["error"]
    assert fetcher.calls == [SUBMISSIONS]  # no document fetched for it
    assert not (cfg.data_dir / "raw").exists()


def test_trail_is_written_per_filing_even_if_the_run_dies(corpus, monkeypatch):
    cfg, storage = corpus
    routes = _routes()
    del routes[INDEX_2024]  # the first (newest) filing fails
    real_save = Storage.save_records

    def dying_save(self, records, *, dry_run=True, **kw):
        raise KeyboardInterrupt  # the 1999 filing: the process is killed

    monkeypatch.setattr(Storage, "save_records", dying_save)
    with pytest.raises(KeyboardInterrupt):
        _run(cfg, storage, fetcher=FakeFetcher(routes))
    monkeypatch.setattr(Storage, "save_records", real_save)
    trail = [json.loads(line) for line in cfg.discovery_errors_path.read_text().splitlines()]
    assert [t["url"] for t in trail] == [INDEX_2024]


def test_trail_write_failure_does_not_mask_the_run(corpus, monkeypatch):
    cfg, storage = corpus
    routes = _routes()
    del routes[INDEX_2024]

    def broken(self, errors, *, run_id=None):
        raise OSError("disk full")

    monkeypatch.setattr(Storage, "record_errors", broken)
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.errors == 1 and rep.converted == 1 and rep.trail_write_failures == 1


def test_consecutive_errors_abort_the_run(tmp_path):
    cfg = Config(data_dir=tmp_path / "d", filings_md_max_consecutive_errors=2)
    storage = Storage(cfg)
    recs = [_record(f"0000320193-2{i}-00000{i}", date(2020 + i, 11, 1), date(2020 + i, 9, 28))
            for i in range(4)]
    storage.save_records(recs, dry_run=False)
    routes = _routes()
    routes[SUBMISSIONS] = json.dumps({"filings": {"recent": {
        "accessionNumber": [r.accession for r in recs],
        "acceptanceDateTime": ["2024-11-01T20:01:36.000Z"] * 4}, "files": []}}).encode()
    blocked = {f"{ARCH}/{r.accession.replace('-', '')}/{r.accession}-index.htm": 403
               for r in recs}
    fetcher = FakeFetcher(routes, status=blocked)  # an EDGAR block
    rep, _ = _run(cfg, storage, fetcher=fetcher)
    assert rep.errors == 2 and rep.aborted and "2 consecutive errors" in rep.aborted
    assert "403" in rep.aborted
    assert len(fetcher.document_calls()) == 2  # the run stopped: no third index page


def _many(tmp_path, n, **cfg_kw):
    cfg = Config(data_dir=tmp_path / "d", **cfg_kw)
    storage = Storage(cfg)
    recs = [_record(f"0000320193-{10 + i // 4:02d}-0000{i:02d}", date(2000 + i // 4, 1 + i % 4, 2),
                    date(1999 + i // 4, 12, 31)) for i in range(n)]
    storage.save_records(recs, dry_run=False)
    return cfg, storage, recs


def test_issuer_level_failure_counts_once_and_does_not_abort(tmp_path):
    cfg, storage, _recs = _many(tmp_path, 25)
    fetcher = FakeFetcher(_routes(), status={SUBMISSIONS: 503})
    rep, _ = _run(cfg, storage, fetcher=fetcher)
    assert rep.aborted is None and rep.errors == 25 and rep.converted == 0
    assert fetcher.calls == [SUBMISSIONS]  # cached: one attempt, no document fetched


def test_not_found_and_absent_accessions_do_not_abort(tmp_path):
    cfg, storage, recs = _many(tmp_path, 3, filings_md_max_consecutive_errors=2)
    routes = _routes()
    routes[SUBMISSIONS] = json.dumps({"filings": {"recent": {
        "accessionNumber": [r.accession for r in recs[1:]],  # recs[0] absent
        "acceptanceDateTime": [""] * 2}, "files": []}}).encode()
    rep, fetcher = _run(cfg, storage, fetcher=FakeFetcher(routes))  # index pages: 404
    assert rep.aborted is None and rep.errors == 3
    assert len(fetcher.document_calls()) == 2


def test_unexpected_exception_counts_toward_the_abort(tmp_path, monkeypatch):
    cfg, storage, recs = _many(tmp_path, 3, filings_md_max_consecutive_errors=2)
    routes = _routes()
    routes[SUBMISSIONS] = json.dumps({"filings": {"recent": {
        "accessionNumber": [r.accession for r in recs],
        "acceptanceDateTime": [""] * 3}, "files": []}}).encode()

    def boom(*a, **k):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr(pipeline_mod, "parse_index_page", boom)
    for r in recs:
        routes[f"{ARCH}/{r.accession.replace('-', '')}/{r.accession}-index.htm"] = b"<html/>"
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.errors == 2 and "parser exploded" in rep.aborted


def test_cli_abort_is_identifiable(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    recs = [_record(f"0000320193-2{i}-00000{i}", date(2020 + i, 11, 1), date(2020 + i, 9, 28))
            for i in range(3)]
    Storage(Config(data_dir=data)).save_records(recs, dry_run=False)
    monkeypatch.setenv("COMPANY_DATA_DIR", str(data))
    routes = _routes()
    routes[SUBMISSIONS] = json.dumps({"filings": {"recent": {
        "accessionNumber": [r.accession for r in recs],
        "acceptanceDateTime": [""] * 3}, "files": []}}).encode()
    blocked = {f"{ARCH}/{r.accession.replace('-', '')}/{r.accession}-index.htm": 403
               for r in recs}
    monkeypatch.setattr(pipeline_mod, "Fetcher",
                        lambda config, **_: FakeFetcher(routes, status=blocked))
    monkeypatch.setattr(Config, "__post_init__", _with(filings_md_max_consecutive_errors=2))
    rc = _cli(tmp_path, "--write")
    assert rc == 1
    report = json.loads((data / "runs.jsonl").read_text().splitlines()[-1])
    assert report["outcome"] == "failed"
    assert "aborted after 2 consecutive errors" in report["fatal"] and "403" in report["fatal"]
    assert report["details"]["filings_markdown"]["aborted"].startswith("aborted after 2")
    assert "aborted after 2 consecutive errors" in capsys.readouterr().err


def _with(**overrides):
    real = Config.__post_init__

    def post_init(self):
        for k, v in overrides.items():
            setattr(self, k, v)
        real(self)
    return post_init


def test_progress_line_every_n_filings(corpus, capsys):
    cfg, storage = corpus
    _run(cfg, storage, progress_every=1)
    err = capsys.readouterr().err.splitlines()
    assert len([line for line in err if line.startswith("filings-markdown progress")]) == 2
    assert "2/2" in err[-1] and "converted=2" in err[-1]


def test_crash_between_md_and_sidecar_writes(corpus, monkeypatch):
    cfg, storage = corpus
    real = pipeline_mod._atomic_write_text

    def crash_on_sidecar(path, data, **kw):
        if str(path).endswith(".sections.json"):
            raise OSError("killed after the .md write")
        return real(path, data, **kw)

    monkeypatch.setattr(pipeline_mod, "_atomic_write_text", crash_on_sidecar)
    with pytest.raises(OSError):
        _run(cfg, storage)
    monkeypatch.setattr(pipeline_mod, "_atomic_write_text", real)
    rep, _ = _run(cfg, storage)
    assert rep.converted == 2
    assert verify(cfg, check_hashes=True) == []


def test_reconversion_crash_leaves_old_hash_then_is_redone(corpus, monkeypatch):
    cfg, storage = corpus
    _run(cfg, storage)
    rec = next(r for r in storage.load_manifest(CIK).values() if r.accession == ACC_2024)
    (cfg.data_dir / rec.markdown_path).write_text("tampered")
    real_save = Storage.save_records

    def crash(self, records, *, dry_run=True, **kw):
        raise OSError("killed before the manifest write")

    monkeypatch.setattr(Storage, "save_records", crash)
    with pytest.raises(OSError):
        _run(cfg, storage)  # new .md on disk, row still has the old hash
    monkeypatch.setattr(Storage, "save_records", real_save)
    # Same content as before the tamper: the re-converted .md matches the stored hash again.
    assert verify(cfg, check_hashes=True) == []
    (cfg.data_dir / rec.markdown_path).write_text("a different conversion")
    assert [f.kind for f in verify(cfg, check_hashes=True)] == ["markdown-hash-mismatch"]
    rep, _ = _run(cfg, storage)
    assert rep.converted == 1 and rep.skipped == 1
    assert verify(cfg, check_hashes=True) == []


@pytest.mark.parametrize("drop", ["markdown_path", "markdown_sha256", "sections_path",
                                  "sections_sha256"])
def test_verify_flags_unpaired_markdown_pointers(corpus, drop):
    cfg, storage = corpus
    _run(cfg, storage)
    path = cfg.manifest_file(CIK)
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    for row in rows:
        if row["accession"] == ACC_1999:
            row.pop(drop)
            if drop == "markdown_path":  # the vault pointer goes with it
                row["local_path"] = row["mime_type"] = row["sha256"] = None
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    kinds = [f.kind for f in verify(cfg)]
    assert "incomplete-record" in kinds


def test_cli_refusal_is_a_local_refusal(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    Storage(Config(data_dir=data)).save_records([_record(*REC_2024)], dry_run=False)
    monkeypatch.setenv("COMPANY_DATA_DIR", str(data))
    routes = _routes()
    routes[INDEX_2024] = (FIX / "index_xml_only.htm").read_bytes()
    monkeypatch.setattr(pipeline_mod, "Fetcher", lambda config, **_: FakeFetcher(routes))
    rc = _cli(tmp_path, "--write")
    assert rc == 3  # nothing new and one failure (the refusal): degraded
    report = json.loads((data / "runs.jsonl").read_text().splitlines()[-1])
    assert report["local_refusals"]["count"] == 1
    assert report["totals"]["docs_failed"] == 1


def test_cli_rejects_a_negative_limit(tmp_path, capsys):
    with pytest.raises(SystemExit):
        _cli(tmp_path, "--limit", "-1")


def test_sgml_ex27_table_stays_text_with_its_tag_labels(tmp_path):
    cfg = Config(data_dir=tmp_path / "d")
    storage = Storage(cfg)
    storage.save_records([_record(*REC_1999)], dry_run=False)
    routes = _routes()
    routes[f"{BASE_1999}/{ACC_1999}.txt"] = (FIX / "sgml_1999_ex27_table.txt").read_bytes()
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1
    rec = next(iter(storage.load_manifest(CIK).values()))
    md = (cfg.data_dir / rec.markdown_path).read_text()
    ex27 = md[md.index("# EX-27"):]
    for label in ("<TABLE> <S> <C>", "<TOTAL-ASSETS> 5,161,000", "<NET-INCOME> 601,000",
                  "<EPS-PRIMARY> 4.20", "</TABLE>"):
        assert label in ex27
    assert "~~" not in md  # no <S> read as strikethrough
    assert "<html" not in md.lower()  # the HTML 10-K body is still converted as HTML


def test_same_name_entries_are_told_apart_by_sequence(tmp_path):
    cfg = Config(data_dir=tmp_path / "d")
    storage = Storage(cfg)
    storage.save_records([_record(*REC_1999)], dry_run=False)
    sgml = (FIX / "sgml_1999.txt").read_text().replace(
        "<FILENAME>ex13.txt\n", "<FILENAME>doc3.txt\n").replace(
        "Plain text exhibit.\nSecond line.", "   ")  # EX-13 empty and named like EX-27
    # (an empty EX-13 is left out: exhibit_refuse_types applies to conversion failures only)
    routes = _routes()
    routes[f"{BASE_1999}/{ACC_1999}.txt"] = sgml.encode()
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1
    rec = next(iter(storage.load_manifest(CIK).values()))
    marks = [(s["seq"], s["name"], s["kept"], s["reason"]) for s in rec.sources[:3]]
    assert marks == [(1, "doc1.txt", "markdown", None), (2, "doc3.txt", "skipped", "empty"),
                     (3, "doc3.txt", "markdown", None)]



# ---- final-review fix wave ----

def _index_with_txt_exhibit() -> bytes:
    return (FIX / "index_2024.htm").read_bytes().replace(
        b"a10-kexhibit4109282024.htm", b"a10-kexhibit4109282024.txt")


def _txt_routes(body: bytes) -> dict[str, bytes]:
    routes = _routes()
    routes[INDEX_2024] = _index_with_txt_exhibit()
    routes[f"{BASE_2024}/a10-kexhibit4109282024.txt"] = body
    return routes


def test_txt_by_url_is_decoded_with_the_fetcher_rule(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    body = "Exhibit 4.1 caf\xe9 cr\xe8me agreement between the parties.\r\n".encode("cp1252")
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(_txt_routes(body)))
    assert rep.converted == 1
    rec = next(iter(storage.load_manifest(CIK).values()))
    md = (cfg.data_dir / rec.markdown_path).read_text()
    assert "café crème" in md and "\ufffd" not in md and "\r" not in md
    entry = next(s for s in rec.sources if s["name"] == "a10-kexhibit4109282024.txt")
    assert entry["sha256"] == hashlib.sha256(body).hexdigest()  # the original bytes


def test_txt_with_replacement_characters_is_refused(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    url = f"{BASE_2024}/a10-kexhibit4109282024.txt"
    fetcher = FakeFetcher(_txt_routes(b"Exhibit caf\xe9 words"),
                          types={url: "text/plain; charset=utf-8"})  # declared, and wrong
    rep, _ = _run(cfg, storage, fetcher=fetcher)
    # an exhibit: left out, the filing converted without it (0.6.1; before, the filing refused)
    assert rep.exhibits_skipped == {"replacement_chars": 1} and rep.converted == 1
    entry = _entry(storage, "a10-kexhibit4109282024.txt")
    assert (entry["reason"], entry["replacement_chars"]) == ("replacement_chars", 1)


def test_wrapped_txt_with_html_body_is_converted_as_html(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    body = (b"<DOCUMENT>\n<TYPE>EX-4.1\n<SEQUENCE>2\n<FILENAME>a.txt\n<TEXT>\n"
            b"<HTML><BODY><P>Exhibit words of the indenture here.</P></BODY></HTML>\n"
            b"</TEXT>\n</DOCUMENT>\n")
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(_txt_routes(body)))
    assert rep.converted == 1
    rec = next(iter(storage.load_manifest(CIK).values()))
    md = (cfg.data_dir / rec.markdown_path).read_text()
    assert "Exhibit words of the indenture here." in md
    assert "<html" not in md.lower() and "<p>" not in md.lower()


def test_filing_with_no_item_is_counted(corpus):
    cfg, storage = corpus
    rep, _ = _run(cfg, storage)
    rec = next(r for r in storage.load_manifest(CIK).values() if r.accession == ACC_1999)
    assert rep.no_items == 1 and rep.no_items_items == [rec.doc_id]
    assert rep.converted == 2  # still written


def test_overwrite_reconverts_up_to_date_filings(corpus):
    cfg, storage = corpus
    _run(cfg, storage)
    rep, fetcher = _run(cfg, storage, overwrite=True)
    assert rep.converted == 2 and rep.skipped == 0 and INDEX_2024 in fetcher.calls
    files = _raw_files(cfg)
    assert all(p.name.endswith((".md", ".sections.json")) for p in files)
    assert verify(cfg, check_hashes=True) == []
    dry, fetcher = _run(cfg, storage, dry_run=True, overwrite=True)
    assert dry.would_convert == 2 and fetcher.calls == []


def test_filings_left_by_the_limit_are_counted(corpus):
    cfg, storage = corpus
    rep, _ = _run(cfg, storage, limit=1)
    assert rep.converted == 1 and rep.left_by_limit == 1
    dry, _ = _run(cfg, storage, dry_run=True, limit=0)
    assert dry.left_by_limit == 1 and dry.skipped == 1


def test_markdown_row_writes_unknown_accepted_at_as_null(corpus):
    cfg, storage = corpus
    storage.save_records([_record("0000320193-05-000001", date(2005, 1, 1),
                                  date(2004, 9, 30))], dry_run=False)
    _run(cfg, storage, year_min=1999, year_max=2024)  # the 2005 one: 404, not written
    rows = _rows(cfg)
    assert "accepted_at" in rows[ACC_1999] and rows[ACC_1999]["accepted_at"] is None
    assert "accepted_at" not in rows["0000320193-05-000001"]  # no Markdown: row unchanged


def test_filings_markdown_saves_manifests_durably(corpus, monkeypatch):
    import company_corpus.storage as storage_mod
    cfg, storage = corpus
    real = storage_mod._atomic_write_text
    seen: list[tuple[str, bool]] = []

    def spy(path, data, **kw):
        seen.append((Path(path).name, kw.get("durable", False)))
        return real(path, data, **kw)

    monkeypatch.setattr(storage_mod, "_atomic_write_text", spy)
    _run(cfg, storage)
    manifest_writes = [d for name, d in seen if name == f"{CIK}.jsonl"]
    assert manifest_writes and all(manifest_writes)
    seen.clear()
    storage.save_records([_record("0000320193-05-000001", date(2005, 1, 1), date(2004, 9, 30))],
                         dry_run=False)  # other commands: durable too (Config.durable_records)
    assert [d for name, d in seen if name == f"{CIK}.jsonl"] == [True]


OTHER = "0000789019"


def _two_issuers(cfg, storage):
    """CIK (damaged below) and OTHER, whose 2024 filing is served under OTHER's own paths."""
    acc = "0000789019-24-000001"
    storage.save_records([FilingRecord(
        cik=OTHER, form_type=FormType.A1, sec_form="10-K", accession=acc, company="Other Co",
        filing_date=date(2024, 7, 30), period_of_report=date(2024, 6, 30))], dry_run=False)
    base = f"https://www.sec.gov/Archives/edgar/data/789019/{acc.replace('-', '')}"
    routes = _routes()
    routes[f"{base}/{acc}-index.htm"] = routes[INDEX_2024].replace(
        b"/320193/000032019324000123/", f"/789019/{acc.replace('-', '')}/".encode())
    for name, body in list(routes.items()):
        if name.startswith(BASE_2024 + "/") and not name.endswith("-index.htm"):
            routes[name.replace(BASE_2024, base)] = body
    routes["https://data.sec.gov/submissions/CIK0000789019.json"] = json.dumps(
        {"filings": {"recent": {"accessionNumber": [acc],
                                "acceptanceDateTime": ["2024-07-30T20:01:36.000Z"]},
                     "files": []}}).encode()
    return FakeFetcher(routes)


@pytest.mark.parametrize("content", ["", "\n  \n"])
def test_empty_manifest_is_skipped_and_counted(corpus, content, capsys):
    cfg, storage = corpus
    fetcher = _two_issuers(cfg, storage)
    cfg.manifest_file(CIK).write_text(content)
    rep = markdown_universe([CIK, OTHER], config=cfg, fetcher=fetcher, storage=storage,
                            dry_run=False)
    assert rep.empty_manifests == 1 and rep.empty_manifest_ciks == [CIK]
    assert rep.errors == 0 and rep.converted == 1  # the run went on to OTHER
    assert "empty manifest" in capsys.readouterr().err
    assert cfg.manifest_file(CIK).read_text() == content  # never rewritten
    dry = markdown_universe([CIK, OTHER], config=cfg, storage=storage, dry_run=True,
                            fetcher=FakeFetcher({}))
    assert dry.empty_manifests == 1 and dry.skipped == 1


@pytest.mark.parametrize("content", ['{"truncated": ', '{"cik": "320193"}\n{"doc'])
def test_unreadable_manifest_is_an_issuer_error_and_the_run_goes_on(tmp_path, content):
    cfg = Config(data_dir=tmp_path / "d", filings_md_max_consecutive_errors=1)
    storage = Storage(cfg)
    storage.save_records([_record(*REC_2024)], dry_run=False)
    fetcher = _two_issuers(cfg, storage)
    cfg.manifest_file(CIK).write_text(content)
    rep = markdown_universe([CIK, OTHER], config=cfg, fetcher=fetcher, storage=storage,
                            dry_run=False, run_id="r1")
    assert rep.errors == 1 and rep.converted == 1 and rep.aborted is None  # not counted
    assert rep.error_items[0]["context"] == CIK and "manifest" in rep.error_items[0]["error"]
    trail = [json.loads(line) for line in cfg.discovery_errors_path.read_text().splitlines()]
    assert [(t["context"], t["run_id"]) for t in trail] == [(CIK, "r1")]
    assert cfg.manifest_file(CIK).read_text() == content  # never read as {} nor rewritten
    dry = markdown_universe([CIK, OTHER], config=cfg, storage=storage, dry_run=True,
                            fetcher=FakeFetcher({}))
    assert dry.errors == 1 and dry.skipped == 1


def test_invalid_utf8_manifest_is_an_issuer_error_and_the_run_goes_on(tmp_path):
    cfg = Config(data_dir=tmp_path / "d", filings_md_max_consecutive_errors=1)
    storage = Storage(cfg)
    storage.save_records([_record(*REC_2024)], dry_run=False)
    fetcher = _two_issuers(cfg, storage)
    content = b'{"cik": "320193", "company": "caf\xe9 \xff"}\n'
    cfg.manifest_file(CIK).write_bytes(content)
    rep = markdown_universe([CIK, OTHER], config=cfg, fetcher=fetcher, storage=storage,
                            dry_run=False, run_id="r1")
    assert rep.errors == 1 and rep.converted == 1 and rep.aborted is None  # not counted
    assert rep.manifest_errors == 1
    item = rep.error_items[0]
    assert item["context"] == CIK and str(cfg.manifest_file(CIK)) in item["error"]
    trail = [json.loads(line) for line in cfg.discovery_errors_path.read_text().splitlines()]
    assert [(t["context"], t["run_id"]) for t in trail] == [(CIK, "r1")]
    assert cfg.manifest_file(CIK).read_bytes() == content  # never rewritten
    dry = markdown_universe([CIK, OTHER], config=cfg, storage=storage, dry_run=True,
                            fetcher=FakeFetcher({}), progress_every=1)
    assert dry.errors == 1 and dry.skipped == 1


def test_limit_ignores_issuer_level_manifest_errors(tmp_path):
    cfg = Config(data_dir=tmp_path / "d")
    storage = Storage(cfg)
    storage.save_records([_record(*REC_2024)], dry_run=False)
    fetcher = _two_issuers(cfg, storage)
    cfg.manifest_file(CIK).write_text('{"truncated": ')
    rep = markdown_universe([CIK, OTHER], config=cfg, fetcher=fetcher, storage=storage,
                            dry_run=False, limit=1)
    assert rep.errors == 1 and rep.converted == 1 and rep.left_by_limit == 0


def test_cli_reports_empty_manifests(corpus, tmp_path, monkeypatch, capsys):
    cfg, _ = corpus
    monkeypatch.setenv("COMPANY_DATA_DIR", str(tmp_path / "data"))
    cfg.manifest_file(CIK).write_text("")
    assert _cli(tmp_path) in (0, 3)
    captured = capsys.readouterr()
    assert "empty-manifests=1" in captured.out
    report = json.loads((tmp_path / "data" / "runs.jsonl").read_text().splitlines()[-1])
    details = report["details"]["filings_markdown"]
    assert details["empty_manifests"] == 1 and details["empty_manifest_ciks"] == [CIK]


def test_new_conversion_parameters_validated():
    assert Config().conversion_missing_words_tolerance == 20
    assert Config().conversion_max_replacement_chars == 0
    for bad in (-1, True, 1.5):
        with pytest.raises(ValueError, match="conversion_missing_words_tolerance"):
            Config(conversion_missing_words_tolerance=bad)
        with pytest.raises(ValueError, match="conversion_max_replacement_chars"):
            Config(conversion_max_replacement_chars=bad)


def test_conversion_tolerances_recorded_in_the_sidecar(tmp_path):
    cfg, storage = _only_2024(tmp_path, conversion_missing_words_tolerance=7,
                              conversion_max_replacement_chars=3)
    _run(cfg, storage)
    rec = next(iter(storage.load_manifest(CIK).values()))
    conv = json.loads((cfg.data_dir / rec.sections_path).read_text())["conversion"]
    assert conv["missing_words_tolerance"] == 7 and conv["max_replacement_chars"] == 3


def test_cli_overwrite_and_summary_counts(corpus, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COMPANY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(pipeline_mod, "Fetcher", lambda config, **_: FakeFetcher(_routes()))
    assert _cli(tmp_path, "--write", "--limit", "1") == 0
    out = capsys.readouterr().out
    assert "no-items=0 left-by-limit=1 " in out
    assert _cli(tmp_path, "--write", "--overwrite") == 0
    out = capsys.readouterr().out
    assert "converted=2 skipped=0" in out and "no-items=1 " in out
    report = json.loads((tmp_path / "data" / "runs.jsonl").read_text().splitlines()[-1])
    details = report["details"]["filings_markdown"]
    assert details["no_items"] == 1 and len(details["no_items_doc_ids"]) == 1
    assert details["left_by_limit"] == 0


# ---- follow-up: charsets ----

_META_LATIN1 = b'<META http-equiv="Content-Type" content="text/html; charset=iso-8859-1">'


def _latin1_html(meta: bool) -> bytes:
    return (b"<HTML><HEAD>" + (_META_LATIN1 if meta else b"") + b"</HEAD><BODY>"
            b"<P>Exhibit caf\xe9 cr\xe8me agreement between the parties.</P></BODY></HTML>")


@pytest.mark.parametrize("meta", [True, False])
def test_wrapped_txt_latin1_html_body_keeps_its_accents(tmp_path, meta):
    cfg, storage = _only_2024(tmp_path)
    body = (b"<DOCUMENT>\n<TYPE>EX-4.1\n<SEQUENCE>2\n<FILENAME>a.txt\n<TEXT>\n"
            + _latin1_html(meta) + b"\n</TEXT>\n</DOCUMENT>\n")
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(_txt_routes(body)))
    assert rep.converted == 1
    rec = next(iter(storage.load_manifest(CIK).values()))
    md = (cfg.data_dir / rec.markdown_path).read_text()
    assert "café crème" in md and "Ã" not in md
    entry = next(s for s in rec.sources if s["name"] == "a10-kexhibit4109282024.txt")
    assert entry["sha256"] == hashlib.sha256(body).hexdigest()  # the bytes as fetched


def _latin1_sgml(meta: bool) -> bytes:
    return (FIX / "sgml_1999.txt").read_bytes().replace(
        b"<HTML><BODY>Annual report body.</BODY></HTML>", _latin1_html(meta))


@pytest.mark.parametrize("meta", [True, False])
def test_sgml_latin1_html_part_keeps_its_accents(tmp_path, meta):
    cfg = Config(data_dir=tmp_path / "d")
    storage = Storage(cfg)
    storage.save_records([_record(*REC_1999)], dry_run=False)
    routes = _routes()
    sgml = _latin1_sgml(meta)
    routes[f"{BASE_1999}/{ACC_1999}.txt"] = sgml
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1
    rec = next(iter(storage.load_manifest(CIK).values()))
    md = (cfg.data_dir / rec.markdown_path).read_text()
    assert "café crème" in md and "Ã" not in md
    assert "Plain text exhibit." in md  # text parts unchanged
    primary = next(s for s in rec.sources if s["seq"] == 1)
    assert primary["sha256"] == hashlib.sha256(_latin1_html(meta)).hexdigest()  # original bytes


def test_wrapped_plain_text_txt_drops_the_wrapper_lines(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    body = (b"<DOCUMENT>\n<TYPE>EX-4.1\n<SEQUENCE>2\n<FILENAME>a.txt\n<DESCRIPTION>INDENTURE\n"
            b"<TEXT>\nExhibit words of the indenture here.\nSecond line.\n</TEXT>\n</DOCUMENT>\n")
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(_txt_routes(body)))
    assert rep.converted == 1
    rec = next(iter(storage.load_manifest(CIK).values()))
    md = (cfg.data_dir / rec.markdown_path).read_text()
    assert "Exhibit words of the indenture here.\nSecond line." in md
    for tag in ("<DOCUMENT>", "<TYPE>", "<SEQUENCE>", "<FILENAME>", "<DESCRIPTION>", "<TEXT>",
                "</TEXT>", "</DOCUMENT>"):
        assert tag not in md, tag
    entry = next(s for s in rec.sources if s["name"] == "a10-kexhibit4109282024.txt")
    assert entry["sha256"] == hashlib.sha256(body).hexdigest()  # the bytes as fetched


# ---- fix round 1: EDGAR's per-document wrapper on .htm files ----

def test_wrapped_htm_exhibit_is_converted_without_its_wrapper(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    routes = _routes()
    url = f"{BASE_2024}/a10-kexhibit31109282024.htm"
    wrapped = (FIX / "ex31_wrapped.htm").read_bytes()  # a real exhibit as EDGAR serves it
    routes[url] = wrapped
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1
    rec = next(iter(storage.load_manifest(CIK).values()))
    md = (cfg.data_dir / rec.markdown_path).read_text()
    sidecar = json.loads((cfg.data_dir / rec.sections_path).read_text())
    (section,) = [s for s in sidecar["sections"] if s["source"] == "a10-kexhibit31109282024.htm"]
    text = md[section["start"]:section["end"]]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    assert lines[0].startswith("#") and lines[1] == "Exhibit 31.1"  # our heading, then the text
    for residue in ("10", "a10-kexhibit31109282024.htm", "Document"):
        assert residue not in lines, residue
    assert lines.count("EX-31.1") == 0
    entry = next(s for s in rec.sources if s["name"] == "a10-kexhibit31109282024.htm")
    assert entry["sha256"] == hashlib.sha256(wrapped).hexdigest()  # the bytes as fetched


# ---- fix round 1: a lossy decode is never hidden as "?" ----

def test_sgml_html_part_with_undecodable_bytes_is_refused_not_hidden(tmp_path):
    cfg = Config(data_dir=tmp_path / "d")
    storage = Storage(cfg)
    storage.save_records([_record(*REC_1999)], dry_run=False)
    routes = _routes()
    url = f"{BASE_1999}/{ACC_1999}.txt"
    routes[url] = (FIX / "sgml_1999.txt").read_bytes().replace(
        b"Annual report body.", b"Annual caf\x81 report body.")  # 0x81: undefined in cp1252
    fetcher = FakeFetcher(routes, types={url: "text/plain; charset=windows-1252"})
    rep, _ = _run(cfg, storage, fetcher=fetcher)
    assert rep.refused == {"replacement_chars": 1} and rep.converted == 0


def test_wrapped_txt_html_body_with_undecodable_bytes_is_refused_not_hidden(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    url = f"{BASE_2024}/a10-kexhibit4109282024.txt"
    body = (b"<DOCUMENT>\n<TYPE>EX-4.1\n<SEQUENCE>2\n<FILENAME>a.txt\n<TEXT>\n"
            b"<HTML><BODY><P>Exhibit caf\x81 words of the indenture.</P></BODY></HTML>\n"
            b"</TEXT>\n</DOCUMENT>\n")
    fetcher = FakeFetcher(_txt_routes(body), types={url: "text/plain; charset=windows-1252"})
    rep, _ = _run(cfg, storage, fetcher=fetcher)
    assert rep.exhibits_skipped == {"replacement_chars": 1} and rep.converted == 1
    assert _entry(storage, "a10-kexhibit4109282024.txt")["reason"] == "replacement_chars"


# ---- 0.6.1: live-run fixes ----

def test_unexpected_document_error_names_the_document(tmp_path, monkeypatch):
    cfg, storage = _only_2024(tmp_path)
    real = pipeline_mod.convert_document

    def flaky(name, data, **kw):
        if name == "a10-kexhibit4109282024.htm":
            raise ValueError("All strings must be XML compatible")
        return real(name, data, **kw)

    monkeypatch.setattr(pipeline_mod, "convert_document", flaky)
    rep, _ = _run(cfg, storage)
    assert rep.errors == 1 and rep.converted == 0
    item = rep.error_items[0]
    assert item["url"] == _exhibit_url()
    assert item["error"] == ("a10-kexhibit4109282024.htm: ValueError: "
                             "All strings must be XML compatible")
    trail = [json.loads(line) for line in cfg.discovery_errors_path.read_text().splitlines()]
    assert trail[-1]["error"].startswith("a10-kexhibit4109282024.htm: ValueError")


_EX4 = "a10-kexhibit4109282024.htm"


def _lossy_exhibit(monkeypatch, marker: bytes = b"Exhibit number 1 "):
    """html_to_markdown loses most words of the one document holding ``marker``."""
    real = convert_mod.html_to_markdown

    def lossy(html, *, max_html_bytes):
        out = real(html, max_html_bytes=max_html_bytes)
        return "Exhibit" if marker in html else out

    monkeypatch.setattr(convert_mod, "html_to_markdown", lossy)


def _entry(storage, name=_EX4) -> dict:
    rec = next(r for r in storage.load_manifest(CIK).values() if r.accession == ACC_2024)
    return next(s for s in rec.sources if s["name"] == name)


def _sidecar(cfg, storage) -> dict:
    rec = next(iter(storage.load_manifest(CIK).values()))
    return json.loads((cfg.data_dir / rec.sections_path).read_text())


def test_exhibit_under_the_word_ratio_is_left_out_not_the_filing(tmp_path, monkeypatch):
    cfg, storage = _only_2024(tmp_path, conversion_missing_words_tolerance=0)
    _lossy_exhibit(monkeypatch)
    rep, _ = _run(cfg, storage)
    assert rep.converted == 1 and rep.refused == {} and rep.errors == 0
    assert rep.exhibits_skipped == {"low_word_ratio": 1}
    entry = _entry(storage)
    assert entry["kept"] == "skipped" and entry["reason"] == "low_word_ratio"
    assert entry["ratio"] == pytest.approx(1 / 14) and entry["sha256"] is not None
    sidecar = _sidecar(cfg, storage)
    assert _EX4 not in [s["name"] for s in sidecar["sources"]]
    assert "EX-4.1" not in [s["name"] for s in sidecar["sections"]]
    assert _EX4 not in sidecar["conversion"]["ratios"]
    (skipped,) = sidecar["conversion"]["skipped"]
    assert {k: v for k, v in skipped.items() if not k.startswith("share")} == {
        "name": _EX4, "type": "EX-4.1", "reason": "low_word_ratio", "ratio": entry["ratio"],
        "counted": False}
    rec = next(iter(storage.load_manifest(CIK).values()))
    assert rep.exhibits_skipped_items == [
        {"doc_id": rec.doc_id, "name": _EX4, "reason": "low_word_ratio"}]
    # one warning line in the trail, found by grep like a refusal
    trail = [json.loads(line) for line in cfg.discovery_errors_path.read_text().splitlines()]
    assert len(trail) == 1
    row = trail[0]
    assert (row["source"], row["status"], row["level"], row["reason"]) == (
        "filings_md", "exhibit_skipped", "warning", "low_word_ratio")
    assert (row["cik"], row["accession"], row["context"], row["document"], row["url"]) == (
        CIK, ACC_2024, rec.doc_id, _EX4, _exhibit_url())
    assert row["error"].startswith(f"{_EX4}: word ratio")


def test_exhibit_with_replacement_characters_is_left_out(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    routes = _routes()
    routes[_exhibit_url()] = (b"<html><body><p>Signed by &#0; the parties &#0; on the "
                              b"date first written.</p></body></html>")
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1 and rep.exhibits_skipped == {"replacement_chars": 1}
    entry = _entry(storage)
    assert (entry["kept"], entry["reason"], entry["replacement_chars"]) == (
        "skipped", "replacement_chars", 2)
    (skipped,) = _sidecar(cfg, storage)["conversion"]["skipped"]
    assert {k: v for k, v in skipped.items() if not k.startswith("share")} == {
        "name": _EX4, "type": "EX-4.1", "reason": "replacement_chars", "replacement_chars": 2,
        "counted": False}


def test_exhibit_too_large_by_index_size_is_left_out_unfetched(tmp_path):
    # 2.5 MB of 2.5 MB + a few KB fetched: the loss floor would refuse it (tested below)
    cfg, storage = _only_2024(tmp_path, max_html_bytes=2_000_000, max_exhibit_loss_share=1.0)
    routes = _routes()
    routes[INDEX_2024] = routes[INDEX_2024].replace(b">120785<", b">2500000<")
    rep, fetcher = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1 and rep.exhibits_skipped == {"too_large": 1}
    assert _exhibit_url() not in fetcher.calls
    entry = _entry(storage)
    assert (entry["kept"], entry["reason"], entry["sha256"], entry["bytes"]) == (
        "skipped", "too_large", None, 2_500_000)


def test_primary_refusal_still_refuses_the_filing_and_counts_no_exhibit(tmp_path, monkeypatch):
    cfg, storage = _only_2024(tmp_path, conversion_missing_words_tolerance=0)
    _lossy_exhibit(monkeypatch, marker=b"Acme makes")  # primary_small.htm
    rep, _ = _run(cfg, storage)
    assert rep.refused == {"low_word_ratio": 1} and rep.converted == 0
    assert rep.exhibits_skipped == {}


def test_primary_too_large_by_index_size_still_refuses(tmp_path):
    cfg, storage = _only_2024(tmp_path, max_html_bytes=1_000_000)  # primary: Size 1503780
    rep, fetcher = _run(cfg, storage)
    assert rep.refused == {"too_large": 1}
    assert fetcher.document_calls() == [INDEX_2024]


def test_a_refused_filing_is_retried_by_the_next_run(tmp_path, monkeypatch):
    cfg, storage = _only_2024(tmp_path, conversion_missing_words_tolerance=0)
    _lossy_exhibit(monkeypatch, marker=b"Acme makes")
    assert _run(cfg, storage)[0].refused == {"low_word_ratio": 1}
    monkeypatch.undo()
    rep, _ = _run(cfg, storage)
    assert rep.converted == 1 and rep.skipped == 0 and rep.refused == {}


def test_cli_reports_the_skipped_exhibits(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    Storage(Config(data_dir=data)).save_records([_record(*REC_2024)], dry_run=False)
    routes = _routes()
    routes[_exhibit_url()] = b"<html><body><p>bad &#0; byte</p></body></html>"
    monkeypatch.setenv("COMPANY_DATA_DIR", str(data))
    monkeypatch.setattr(pipeline_mod, "Fetcher", lambda config, **_: FakeFetcher(routes))
    assert _cli(tmp_path, "--write") == 0
    out = capsys.readouterr().out
    assert "  exhibits skipped: replacement_chars=1" in out
    report = json.loads((data / "runs.jsonl").read_text().splitlines()[-1])
    assert report["details"]["filings_markdown"]["exhibits_skipped"] == {"replacement_chars": 1}
    items = report["details"]["filings_markdown"]["exhibits_skipped_items"]
    assert [(i["name"], i["reason"]) for i in items] == [(_EX4, "replacement_chars")]


def test_only_skipped_exhibits_reconverts_just_those_filings(tmp_path, monkeypatch):
    cfg = Config(data_dir=tmp_path / "d", conversion_missing_words_tolerance=0)
    storage = Storage(cfg)
    storage.save_records([_record(*REC_2024), _record(*REC_1999)], dry_run=False)
    _lossy_exhibit(monkeypatch)
    rep, _ = _run(cfg, storage)
    assert rep.converted == 2 and rep.exhibits_skipped == {"low_word_ratio": 1}
    monkeypatch.undo()  # the converter fixed
    rep, fetcher = _run(cfg, storage, only_skipped_exhibits=True)
    assert rep.converted == 1 and rep.skipped == 0 and rep.exhibits_skipped == {}
    assert INDEX_1999 not in fetcher.calls  # only the filing with a left-out exhibit
    assert _entry(storage)["kept"] == "markdown"
    rep, fetcher = _run(cfg, storage, only_skipped_exhibits=True)  # nothing left to retry
    assert rep.converted == 0 and fetcher.calls == []


def test_only_skipped_exhibits_ignores_empty_exhibits(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    routes = _routes()
    routes[_exhibit_url()] = b"<html><body>   </body></html>"
    _run(cfg, storage, fetcher=FakeFetcher(routes))
    rep, fetcher = _run(cfg, storage, fetcher=FakeFetcher(routes), only_skipped_exhibits=True)
    assert rep.converted == 0 and fetcher.calls == []


def test_cli_only_skipped_exhibits_flag(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    Storage(Config(data_dir=data)).save_records([_record(*REC_2024)], dry_run=False)
    routes = _routes()
    routes[_exhibit_url()] = b"<html><body><p>bad &#0; byte</p></body></html>"
    monkeypatch.setenv("COMPANY_DATA_DIR", str(data))
    monkeypatch.setattr(pipeline_mod, "Fetcher", lambda config, **_: FakeFetcher(routes))
    assert _cli(tmp_path, "--write") == 0
    routes[_exhibit_url()] = _exhibit_html(1)
    assert _cli(tmp_path, "--write", "--only-skipped-exhibits") == 0
    out = capsys.readouterr().out
    assert "converted=1 skipped=0" in out
    report = json.loads((data / "runs.jsonl").read_text().splitlines()[-1])
    assert report["details"]["filings_markdown"]["exhibits_skipped"] == {}


# ---- fix wave (task review) ----

def _ex4_typed_as_the_form(routes: dict[str, bytes]) -> None:
    """The EX-4.1 row retyped ``10-K``: a primary document split over two rows."""
    old = b'a10-kexhibit4109282024.htm</a></td>\n            <td scope="row">EX-4.1</td>'
    assert old in routes[INDEX_2024]
    routes[INDEX_2024] = routes[INDEX_2024].replace(
        old, old.replace(b">EX-4.1<", b">10-K<"))


def test_second_row_typed_as_the_form_refuses_the_filing_on_failure(tmp_path):
    cfg, storage = _only_2024(tmp_path)
    routes = _routes()
    _ex4_typed_as_the_form(routes)
    routes[_exhibit_url()] = b"<html><body><p>Part II &#0; of the report.</p></body></html>"
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.refused == {"replacement_chars": 1} and rep.converted == 0
    assert rep.exhibits_skipped == {}
    assert "(typed 10-K, the filing's form)" in rep.refused_items[0]["error"]


def test_second_row_typed_as_the_form_too_large_refuses_before_download(tmp_path):
    cfg, storage = _only_2024(tmp_path, max_html_bytes=2_000_000)
    routes = _routes()
    _ex4_typed_as_the_form(routes)
    routes[INDEX_2024] = routes[INDEX_2024].replace(b">120785<", b">2500000<")
    rep, fetcher = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.refused == {"too_large": 1} and rep.exhibits_skipped == {}
    assert fetcher.document_calls() == [INDEX_2024]


def test_config_exhibit_floor_parameters_default_and_validate():
    cfg = Config()
    assert cfg.exhibit_refuse_types == ("EX-13",) and cfg.max_exhibit_loss_share == 0.10
    assert Config(exhibit_refuse_types=[" ex-13 ", "EX-99"]).exhibit_refuse_types == (
        "EX-13", "EX-99")
    assert Config(exhibit_refuse_types=()).exhibit_refuse_types == ()
    for bad in ("EX-13", ("",), (13,), None):
        with pytest.raises(ValueError, match="exhibit_refuse_types"):
            Config(exhibit_refuse_types=bad)
    for bad in (-0.01, 1.5, True, "0.1", None):
        with pytest.raises(ValueError, match="max_exhibit_loss_share"):
            Config(max_exhibit_loss_share=bad)
    assert Config(max_exhibit_loss_share=0).max_exhibit_loss_share == 0


def _retype_ex4(routes: dict[str, bytes], new_type: bytes) -> None:
    old = b'a10-kexhibit4109282024.htm</a></td>\n            <td scope="row">EX-4.1</td>'
    routes[INDEX_2024] = routes[INDEX_2024].replace(
        old, old.replace(b">EX-4.1<", b">" + new_type + b"<"))


_BAD_EXHIBIT = b"<html><body><p>Annual report &#0; to the shareholders.</p></body></html>"


@pytest.mark.parametrize("ex_type", [b"EX-13", b"ex-13.1", b"EX-13.01", b"EX-13 (a)"])
def test_exhibit_of_a_refuse_type_refuses_the_filing(tmp_path, ex_type):
    cfg, storage = _only_2024(tmp_path, max_exhibit_loss_share=1.0)
    routes = _routes()
    _retype_ex4(routes, ex_type)
    routes[_exhibit_url()] = _BAD_EXHIBIT
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.refused == {"replacement_chars": 1} and rep.converted == 0
    assert rep.exhibits_skipped == {}
    assert "Config.exhibit_refuse_types" in rep.refused_items[0]["error"]


@pytest.mark.parametrize("ex_type", [b"EX-130", b"EX-1", b"EX-4.1"])
def test_exhibit_of_another_type_is_still_left_out(tmp_path, ex_type):
    cfg, storage = _only_2024(tmp_path, max_exhibit_loss_share=1.0)
    routes = _routes()
    _retype_ex4(routes, ex_type)
    routes[_exhibit_url()] = _BAD_EXHIBIT
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1 and rep.exhibits_skipped == {"replacement_chars": 1}


def test_refuse_types_are_configurable(tmp_path):
    cfg, storage = _only_2024(tmp_path, exhibit_refuse_types=("EX-4",), max_exhibit_loss_share=1.0)
    routes = _routes()
    routes[_exhibit_url()] = _BAD_EXHIBIT  # EX-4.1
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.refused == {"replacement_chars": 1}
    cfg, storage = _only_2024(tmp_path / "b", exhibit_refuse_types=(), max_exhibit_loss_share=1.0)
    routes = _routes()
    _retype_ex4(routes, b"EX-13")
    routes[_exhibit_url()] = _BAD_EXHIBIT
    assert _run(cfg, storage, fetcher=FakeFetcher(routes))[0].converted == 1


def test_exhibit_of_a_refuse_type_too_large_refuses_before_download(tmp_path):
    cfg, storage = _only_2024(tmp_path, max_html_bytes=2_000_000, max_exhibit_loss_share=1.0)
    routes = _routes()
    _retype_ex4(routes, b"EX-13")
    routes[INDEX_2024] = routes[INDEX_2024].replace(b">120785<", b">2500000<")
    rep, fetcher = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.refused == {"too_large": 1} and fetcher.document_calls() == [INDEX_2024]


def _text_words(routes: dict[str, bytes]) -> dict[str, int]:
    """Source words of each text document of the 2024 filing (what the pipeline converts)."""
    from company_corpus.filings_md import parse_index_page

    rows = parse_index_page(routes[INDEX_2024].decode(), base_url=BASE_2024)
    return {r.name: convert_mod.visible_words(routes[r.url]) for r in rows
            if r.name.endswith(".htm")}


def test_exhibit_loss_share_by_words_refuses_the_filing(tmp_path, monkeypatch):
    words = _text_words(_routes())
    share = words[_EX4] / sum(words.values())
    assert 0 < share < 0.10  # the default admits it (the left-out tests above)
    cfg, storage = _only_2024(tmp_path, conversion_missing_words_tolerance=0,
                              max_exhibit_loss_share=share - 1e-6,
                              exhibit_loss_exempt_types=())  # the EX-4.1 counts
    _lossy_exhibit(monkeypatch)
    rep, _ = _run(cfg, storage)
    assert rep.refused == {"exhibit_loss": 1} and rep.converted == 0
    assert rep.exhibits_skipped == {}
    message = rep.refused_items[0]["error"]
    assert _EX4 in message and f"{share:.3f}" in message and "low_word_ratio" in message
    trail = [json.loads(line) for line in cfg.discovery_errors_path.read_text().splitlines()]
    assert [(r["status"], r["reason"]) for r in trail] == [("refused", "exhibit_loss")]


def test_exhibit_loss_share_is_recorded_in_the_sidecar(tmp_path, monkeypatch):
    words = _text_words(_routes())
    cfg, storage = _only_2024(tmp_path, conversion_missing_words_tolerance=0,
                              exhibit_loss_exempt_types=())  # the EX-4.1 counts
    _lossy_exhibit(monkeypatch)
    rep, _ = _run(cfg, storage)
    assert rep.converted == 1
    conversion = _sidecar(cfg, storage)["conversion"]
    assert conversion["exhibit_loss_share"] == pytest.approx(words[_EX4] / sum(words.values()))
    assert conversion["max_exhibit_loss_share"] == 0.10
    assert conversion["exhibit_refuse_types"] == ["EX-13"]


def test_exhibit_loss_share_counts_an_unparsed_exhibit_by_bytes(tmp_path):
    # The EX-4.1 is too large (index Size 2.5 MB), so its words are never counted: its share is
    # its bytes over all text documents' bytes (the others as fetched), here nearly 1.
    cfg, storage = _only_2024(tmp_path, max_html_bytes=2_000_000,
                              exhibit_loss_exempt_types=())  # the EX-4.1 counts
    routes = _routes()
    routes[INDEX_2024] = routes[INDEX_2024].replace(b">120785<", b">2500000<")
    rep, fetcher = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.refused == {"exhibit_loss": 1} and _exhibit_url() not in fetcher.calls
    others = sum(len(routes[f"{BASE_2024}/{n}"]) for n in _text_words(routes) if n != _EX4)
    share = 2_500_000 / (2_500_000 + others)
    message = rep.refused_items[0]["error"]
    assert f"{share:.3f}" in message and "too_large" in message and "bytes" in message


def test_an_empty_exhibit_loses_no_words(tmp_path):
    cfg, storage = _only_2024(tmp_path, max_exhibit_loss_share=0.0)
    routes = _routes()
    routes[_exhibit_url()] = b"<html><body>   </body></html>"
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1 and rep.exhibits_skipped == {"empty": 1}
    assert _sidecar(cfg, storage)["conversion"]["exhibit_loss_share"] == 0.0


def test_config_exhibit_loss_exempt_types_default_and_validate():
    assert Config().exhibit_loss_exempt_types == ("EX-10", "EX-4")
    assert Config(exhibit_loss_exempt_types=[" ex-99 "]).exhibit_loss_exempt_types == ("EX-99",)
    assert Config(exhibit_loss_exempt_types=()).exhibit_loss_exempt_types == ()
    for bad in ("EX-10", ("",), (10,), None):
        with pytest.raises(ValueError, match="exhibit_loss_exempt_types"):
            Config(exhibit_loss_exempt_types=bad)


@pytest.mark.parametrize("ex_type, exempt", [
    (b"EX-10", True), (b"ex-10.11", True), (b"EX-4", True), (b"EX-4.1", True),
    (b"EX-40", False), (b"EX-21", False)])
def test_exhibit_of_an_exempt_type_is_left_out_without_counting_toward_the_loss(
        tmp_path, ex_type, exempt):
    cfg, storage = _only_2024(tmp_path, max_exhibit_loss_share=0.0)
    routes = _routes()
    _retype_ex4(routes, ex_type)
    routes[_exhibit_url()] = _BAD_EXHIBIT
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    if exempt:  # still left out, visible and retryable, but loses nothing
        assert rep.converted == 1 and rep.exhibits_skipped == {"replacement_chars": 1}
        assert _sidecar(cfg, storage)["conversion"]["exhibit_loss_share"] == 0.0
        assert _sidecar(cfg, storage)["conversion"]["exhibit_loss_exempt_types"] == [
            "EX-10", "EX-4"]
        assert _entry(storage)["reason"] == "replacement_chars"
    else:
        assert rep.refused == {"exhibit_loss": 1} and rep.converted == 0


def test_exempt_types_match_like_refuse_types_never_the_xbrl_exhibits():
    # EX-101.* rows are never text documents; the rule must not match them all the same.
    match = pipeline_mod._type_matches
    prefixes = Config().exhibit_loss_exempt_types
    for t in ("EX-10", "ex-10.11", "EX-10 (a)", "EX-4", "EX-4.1"):
        assert match(t, prefixes), t
    for t in ("EX-101", "EX-101.INS", "EX-101.SCH", "EX-40", "EX-104", "EX-21"):
        assert not match(t, prefixes), t


def test_an_exempt_too_large_exhibit_does_not_count_by_bytes(tmp_path):
    cfg, storage = _only_2024(tmp_path, max_html_bytes=2_000_000)  # EX-4.1, 2.5 MB
    routes = _routes()
    routes[INDEX_2024] = routes[INDEX_2024].replace(b">120785<", b">2500000<")
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1 and rep.exhibits_skipped == {"too_large": 1}


def test_refuse_types_win_over_the_exemption(tmp_path):
    cfg, storage = _only_2024(tmp_path, exhibit_refuse_types=("EX-4",),
                              max_exhibit_loss_share=1.0)
    routes = _routes()
    routes[_exhibit_url()] = _BAD_EXHIBIT  # EX-4.1: both refused and exempt
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.refused == {"replacement_chars": 1}


# ---- fix wave 2 ----

def test_an_empty_second_row_typed_as_the_form_is_left_out(tmp_path):
    # Nothing is lost: it is left out and notified, as any empty exhibit.
    cfg, storage = _only_2024(tmp_path)
    routes = _routes()
    _ex4_typed_as_the_form(routes)
    routes[_exhibit_url()] = b"<html><body>   </body></html>"
    rep, _ = _run(cfg, storage, fetcher=FakeFetcher(routes))
    assert rep.converted == 1 and rep.exhibits_skipped == {"empty": 1}
    assert _entry(storage)["reason"] == "empty"


def test_a_type_prefix_matches_unless_a_digit_follows():
    match = pipeline_mod._type_matches
    for t in ("EX-10", "EX-10A", "ex-10.1", "EX-10(a)", "EX-10 (a)", "EX-10-K", "EX-10_1"):
        assert match(t, ("EX-10",)), t
    for t in ("EX-101", "EX-101.INS", "EX-104", "EX-1", "EX-21"):
        assert not match(t, ("EX-10",)), t
    assert match("EX-13A", ("EX-13",)) and not match("EX-130", ("EX-13",))
    assert match("EX-4(ll)", ("EX-4",)) and not match("EX-40", ("EX-4",))


@pytest.mark.parametrize("name", ["exhibit_refuse_types", "exhibit_loss_exempt_types"])
def test_type_prefixes_must_end_alphanumeric_and_are_deduplicated(name):
    for bad in (("EX-",), ("EX-10.",), ("EX-13", "EX-4(")):
        with pytest.raises(ValueError, match=name):
            Config(**{name: bad})
    assert getattr(Config(**{name: ("EX-10", "ex-10 ", "EX-4", "EX-10")}), name) == (
        "EX-10", "EX-4")


def test_each_left_out_exhibit_records_its_share_counted_or_exempt(tmp_path, monkeypatch):
    words = _text_words(_routes())
    cfg, storage = _only_2024(tmp_path, conversion_missing_words_tolerance=0)
    _lossy_exhibit(monkeypatch)  # the EX-4.1, exempt by default
    rep, _ = _run(cfg, storage)
    assert rep.converted == 1
    conversion = _sidecar(cfg, storage)["conversion"]
    (entry,) = conversion["skipped"]
    assert entry["share"] == pytest.approx(words[_EX4] / sum(words.values()))
    assert (entry["share_unit"], entry["counted"]) == ("words", False)
    assert conversion["exhibit_loss_share"] == 0.0
    assert isinstance(conversion["exhibit_loss_share"], float)


def test_a_too_large_exhibit_records_its_share_by_bytes(tmp_path):
    cfg, storage = _only_2024(tmp_path, max_html_bytes=2_000_000, max_exhibit_loss_share=1.0,
                              exhibit_loss_exempt_types=())
    routes = _routes()
    routes[INDEX_2024] = routes[INDEX_2024].replace(b">120785<", b">2500000<")
    _run(cfg, storage, fetcher=FakeFetcher(routes))
    conversion = _sidecar(cfg, storage)["conversion"]
    (entry,) = conversion["skipped"]
    assert (entry["share_unit"], entry["counted"]) == ("bytes", True)
    assert conversion["exhibit_loss_share"] == pytest.approx(entry["share"])


def test_exhibit_loss_share_is_a_float_with_nothing_left_out(corpus):
    cfg, storage = corpus
    _run(cfg, storage)
    rec = next(r for r in storage.load_manifest(CIK).values() if r.accession == ACC_2024)
    share = json.loads((cfg.data_dir / rec.sections_path).read_text())[
        "conversion"]["exhibit_loss_share"]
    assert share == 0.0 and isinstance(share, float)


# ---- MarkItDown (the [live] extra) is checked before the first request ----

def _without_markitdown(monkeypatch):
    import sys
    for name in [m for m in sys.modules if m == "markitdown" or m.startswith("markitdown.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "markitdown", None)  # import markitdown -> ImportError


def test_write_without_markitdown_fails_before_any_request(corpus, monkeypatch):
    from company_corpus.live.documents import MarkItDownUnavailable

    cfg, storage = corpus
    _without_markitdown(monkeypatch)
    fetcher = FakeFetcher(_routes())
    with pytest.raises(MarkItDownUnavailable, match=r"\[live\]"):
        _run(cfg, storage, fetcher=fetcher)
    assert fetcher.calls == []
    assert not (cfg.data_dir / "raw").exists()


def test_dry_run_without_markitdown_still_counts(corpus, monkeypatch):
    cfg, storage = corpus
    _without_markitdown(monkeypatch)
    rep, fetcher = _run(cfg, storage, dry_run=True)
    assert rep.would_convert == 2 and fetcher.calls == []


def test_cli_write_without_markitdown_exits_non_zero_unfetched(corpus, tmp_path, monkeypatch,
                                                                 capsys):
    monkeypatch.setenv("COMPANY_DATA_DIR", str(tmp_path / "data"))
    _without_markitdown(monkeypatch)
    fake = FakeFetcher(_routes())
    monkeypatch.setattr(pipeline_mod, "Fetcher", lambda config, **_: fake)
    rc = _cli(tmp_path, "--write")
    assert rc != 0
    assert "pip install 'myopenfund-company-corpus[live]'" in capsys.readouterr().err
    assert fake.calls == []
    report = json.loads((tmp_path / "data" / "runs.jsonl").read_text().splitlines()[-1])
    assert report["outcome"] == "failed" and "MarkItDown" in report["fatal"]
