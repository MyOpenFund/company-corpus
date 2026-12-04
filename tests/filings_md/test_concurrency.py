"""filings-markdown with several workers: one SEC budget, one writer, sequential semantics."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict
from datetime import date
from pathlib import Path

import pytest
import requests

from company_corpus.config import Config
from company_corpus.filings_md import pipeline as pipeline_mod
from company_corpus.filings_md.pipeline import MarkdownReport, _CountingFetcher, markdown_universe
from company_corpus.http import Fetcher
from company_corpus.storage import Storage
from company_corpus.verify import verify

# ---- one SEC budget: counting and spacing across threads ----


class _SlowReport(MarkdownReport):
    """A report whose counters yield the GIL between read and write: an unguarded ``+=`` from
    several threads loses increments."""

    def __getattribute__(self, name):
        value = super().__getattribute__(name)
        if name in ("requests", "bytes_fetched"):
            time.sleep(0)  # another thread may write now: this value is then stale
        return value


class _Inner:
    def get(self, url, **_):
        resp = requests.Response()
        resp.status_code, resp._content, resp.url = 200, b"abc", url
        return resp


def _hammer(n_threads: int, n_calls: int, call) -> None:
    barrier = threading.Barrier(n_threads)

    def run():
        barrier.wait()
        for _ in range(n_calls):
            call()

    threads = [threading.Thread(target=run) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def test_requests_and_bytes_are_counted_exactly_across_threads():
    report = _SlowReport()
    http = _CountingFetcher(_Inner(), report)
    _hammer(8, 100, lambda: http.get("https://www.sec.gov/x"))
    assert report.requests == 800
    assert report.bytes_fetched == 800 * 3


class _Session:
    """A requests-like session: records when each request is sent, answers 200."""

    def __init__(self):
        self.headers: dict = {}
        self.verify = True
        self.sent: list[float] = []
        self._lock = threading.Lock()

    def get(self, url, **_):
        with self._lock:
            self.sent.append(time.monotonic())
        resp = requests.Response()
        resp.status_code, resp._content, resp.url = 200, b"{}", url
        return resp


class _Stamped(Fetcher):
    """Records the instant the throttle lets each request go (under the throttle's lock)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.released: list[float] = []

    def _throttle_unlocked(self, url):
        super()._throttle_unlocked(url)
        self.released.append(self._last_request[self._throttle_key(url)])


def test_the_pipeline_fetcher_spaces_requests_across_threads(monkeypatch):
    delay = 0.02  # min_delay_seconds of this test (the real one is 1/8 s)
    monkeypatch.setattr(Config, "min_delay_seconds", property(lambda self: delay))
    built = {}

    def fetcher(config, **kw):
        built.update(kw)
        f = _Stamped(config, session=_Session(), **kw)
        built["fetcher"] = f
        return f

    monkeypatch.setattr(pipeline_mod, "Fetcher", fetcher)
    f = pipeline_mod.sec_run_fetcher(Config(), workers=4)
    assert built["thread_safe"] is True
    _hammer(4, 5, lambda: f.get("https://www.sec.gov/Archives/x"))
    released = sorted(f.released)
    assert len(released) == 20
    gaps = [b - a for a, b in zip(released, released[1:], strict=False)]
    assert min(gaps) >= delay - 1e-6  # the throttle's own release times: deterministic
    assert len(f.session.sent) == 20


def test_the_sec_hosts_share_one_budget(monkeypatch):
    """www.sec.gov (documents) and data.sec.gov (submissions JSON) are one requester for the
    SEC: their requests are spaced together, not 8 per second each."""
    delay = 0.02
    monkeypatch.setattr(Config, "min_delay_seconds", property(lambda self: delay))
    monkeypatch.setattr(pipeline_mod, "Fetcher",
                        lambda config, **kw: _Stamped(config, session=_Session(), **kw))
    f = pipeline_mod.sec_run_fetcher(Config(), workers=4)
    urls = iter(["https://www.sec.gov/Archives/x", "https://data.sec.gov/submissions/x.json"]
                * 10)
    lock = threading.Lock()

    def get():
        with lock:
            url = next(urls)
        f.get(url)

    _hammer(4, 5, get)
    released = sorted(f.released)
    assert len(released) == 20
    assert min(b - a for a, b in zip(released, released[1:], strict=False)) >= delay - 1e-6


def test_the_connection_pool_grows_with_the_workers():
    def pool(workers):
        session = pipeline_mod.sec_run_fetcher(Config(), workers=workers).session
        return session.get_adapter("https://www.sec.gov/")._pool_maxsize

    assert pool(1) == pool(4) == 10  # requests' default, untouched
    assert pool(16) == 16


# ---- one submissions JSON per issuer per run, shared by the workers ----

def _gated_fetcher(routes, status=None):
    """A FakeFetcher whose submissions request waits for ``release``; ``entered`` is set when
    the first one arrives."""
    from .test_pipeline import SUBMISSIONS, FakeFetcher

    entered, release = threading.Event(), threading.Event()
    fake = FakeFetcher(routes, status=status)
    real_get = fake.get

    def get(url, **kw):
        if url == SUBMISSIONS:
            fake.calls.append("submissions-entered")
            entered.set()
            assert release.wait(5)
        return real_get(url, **kw)

    fake.get = get
    return fake, entered, release


def _two_of_one_issuer(fake, entered, release, cfg):
    """Two filings of one issuer worked at once, the second started while the first is inside
    the submissions request; returns their results."""
    from .test_pipeline import ACC_1999, ACC_2024, REC_1999, REC_2024, _record

    http = _CountingFetcher(fake, MarkdownReport())
    cache = pipeline_mod._acceptance_cache(http, cfg)
    results = {}

    def work(rec):
        results[rec.accession] = pipeline_mod._work(rec, http=http, config=cfg, accepted=cache)

    t1 = threading.Thread(target=work, args=(_record(*REC_2024),))
    t1.start()
    assert entered.wait(5)
    t2 = threading.Thread(target=work, args=(_record(*REC_1999),))
    t2.start()
    # A second submissions request would show at once; the shared cache makes t2 wait instead.
    deadline = time.monotonic() + 0.05
    while fake.calls.count("submissions-entered") < 2 and time.monotonic() < deadline:
        time.sleep(0.001)
    release.set()
    t1.join(5)
    t2.join(5)
    return results[ACC_2024], results[ACC_1999]


def test_two_filings_of_one_issuer_in_flight_fetch_its_submissions_once(tmp_path):
    from .test_pipeline import SUBMISSIONS, _routes

    fake, entered, release = _gated_fetcher(_routes())
    first, second = _two_of_one_issuer(fake, entered, release, Config(data_dir=tmp_path))
    assert fake.calls.count(SUBMISSIONS) == 1
    assert first.outcome == second.outcome == "converted"
    assert first.accepted_at == "2024-11-01T16:01:36-04:00" and second.accepted_at is None


def test_a_failed_submissions_json_counts_toward_the_abort_once(tmp_path):
    from .test_pipeline import SUBMISSIONS, _routes

    fake, entered, release = _gated_fetcher(_routes(), status={SUBMISSIONS: 503})
    first, second = _two_of_one_issuer(fake, entered, release, Config(data_dir=tmp_path))
    assert fake.calls.count(SUBMISSIONS) == 1
    assert sorted([first.outcome, second.outcome]) == ["error", "error_not_counted"]
    assert first.item["url"] == second.item["url"] == SUBMISSIONS
    assert "503" in first.item["error"] and "503" in second.item["error"]


# ---- the concurrent run: same outputs, one writer, sequential semantics ----

def _accession(i: int) -> str:
    return f"0000320193-{10 + i:02d}-0000{i:02d}"


def _index(accession: str) -> str:
    from .test_pipeline import ARCH

    return f"{ARCH}/{accession.replace('-', '')}/{accession}-index.htm"


def _filings(tmp_path, name: str, n: int, **cfg_kw):
    """``n`` 10-Ks of one issuer (newest first: index 0) plus the 1999 SGML one, and a fake
    EDGAR serving them all: each filing is a copy of the 2024 one in its own folder."""
    from .test_pipeline import BASE_2024, FIX, INDEX_2024, REC_1999, SUBMISSIONS, _record, _routes

    cfg = Config(data_dir=tmp_path / name, **cfg_kw)
    storage = Storage(cfg)
    recs = [_record(_accession(i), date(2025 - i, 11, 1), date(2025 - i, 9, 28))
            for i in range(n)]
    storage.save_records([*recs, _record(*REC_1999)], dry_run=False)
    routes = _routes()
    folder = BASE_2024.rsplit("/", 1)[1]
    copies = {url: body for url, body in routes.items() if url.startswith(BASE_2024 + "/")}
    for rec in recs:
        routes[_index(rec.accession)] = routes[INDEX_2024]
        for url, body in copies.items():
            routes[url.replace(folder, rec.accession.replace("-", ""))] = body
    routes[SUBMISSIONS] = json.dumps({"filings": {"recent": {
        "accessionNumber": [r.accession for r in recs] + [REC_1999[0]],
        "acceptanceDateTime": ["2024-11-01T20:01:36.000Z"] * n + ["1999-12-08T05:00:00.000Z"]},
        "files": []}}).encode()
    routes["xml-only"] = (FIX / "index_xml_only.htm").read_bytes()
    return cfg, storage, recs, routes


def _universe(cfg, storage, fetcher, **kw):
    from .test_pipeline import CIK

    kw.setdefault("dry_run", False)
    return markdown_universe([CIK], config=cfg, fetcher=fetcher, storage=storage,
                             run_id="r1", **kw)


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _manifest(cfg) -> list[dict]:
    from .test_pipeline import CIK

    rows = [json.loads(line) for line in cfg.manifest_file(CIK).read_text().splitlines()
            if line.strip()]
    return sorted(rows, key=lambda r: r["accession"])


def _trail(cfg) -> list[dict]:
    path = cfg.discovery_errors_path
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return sorted(({k: v for k, v in r.items() if k != "ts"} for r in rows),
                  key=lambda r: json.dumps(r, sort_keys=True))


def _counters(rep: MarkdownReport) -> dict:
    out = asdict(rep)
    for key in ("error_items", "refused_items", "exhibits_skipped_items", "no_items_items"):
        out[key] = sorted(out[key], key=lambda x: json.dumps(x, sort_keys=True))
    out.pop("workers", None)
    out.pop("wall_seconds", None)
    return out


def _mixed(routes, recs):
    """One filing refused (no primary), one missing (404), the rest converted."""
    from .test_pipeline import FakeFetcher

    routes = dict(routes)
    routes[_index(recs[2].accession)] = routes["xml-only"]
    del routes[_index(recs[4].accession)]
    return FakeFetcher(routes)


def test_one_and_four_workers_write_the_same_corpus(tmp_path):
    runs = {}
    for workers in (1, 4):
        cfg, storage, recs, routes = _filings(tmp_path, f"w{workers}", 9)
        rep = _universe(cfg, storage, _mixed(routes, recs), workers=workers)
        runs[workers] = (cfg, rep)
    (cfg1, rep1), (cfg4, rep4) = runs[1], runs[4]
    assert rep1.converted == 8 and rep1.refused == {"no_primary": 1} and rep1.errors == 1
    assert _counters(rep4) == _counters(rep1)
    assert _tree(cfg4.data_dir / "raw") == _tree(cfg1.data_dir / "raw")
    assert _manifest(cfg4) == _manifest(cfg1)
    assert _trail(cfg4) == _trail(cfg1)


def _spy_executor(monkeypatch) -> list:
    made = []
    real = pipeline_mod.ThreadPoolExecutor

    def spy(*a, **kw):
        executor = real(*a, **kw)
        made.append((kw.get("max_workers", a[0] if a else None), executor))
        return executor

    monkeypatch.setattr(pipeline_mod, "ThreadPoolExecutor", spy)
    return made


def test_workers_default_to_the_config_and_are_validated(tmp_path, monkeypatch):
    from .test_pipeline import FakeFetcher

    made = _spy_executor(monkeypatch)
    cfg, storage, recs, routes = _filings(tmp_path, "d", 2, filings_md_workers=3)
    rep = _universe(cfg, storage, FakeFetcher(routes))
    assert rep.converted == 3 and [m for m, _ in made] == [3]
    for bad in (0, 17, True, "2"):
        with pytest.raises(ValueError, match="workers"):
            _universe(cfg, storage, FakeFetcher(routes), workers=bad)


def test_one_worker_and_a_dry_run_start_no_thread(tmp_path, monkeypatch):
    from .test_pipeline import FakeFetcher

    made = _spy_executor(monkeypatch)
    cfg, storage, recs, routes = _filings(tmp_path, "d", 3)
    dry = _universe(cfg, storage, FakeFetcher(routes), workers=4, dry_run=True)
    assert dry.would_convert == 4 and dry.requests == 0
    rep = _universe(cfg, storage, FakeFetcher(routes), workers=1)
    assert rep.converted == 4 and made == []


def test_limit_counts_the_filings_submitted(tmp_path):
    from .test_pipeline import FakeFetcher

    written = {}
    for workers in (1, 4):
        cfg, storage, recs, routes = _filings(tmp_path, f"w{workers}", 8)
        rep = _universe(cfg, storage, FakeFetcher(routes), workers=workers, limit=3)
        assert rep.converted == 3 and rep.left_by_limit == 6
        written[workers] = [r["accession"] for r in _manifest(cfg) if r.get("markdown_path")]
    assert written[4] == written[1] == sorted(_accession(i) for i in range(3))


class _Gate:
    """Fake EDGAR whose index pages of the filings in ``held`` wait for ``release``; those of
    the filings in ``late`` wait until ``busy`` filings are held (so work is in flight)."""

    thread_safe = True

    def __init__(self, routes, *, status=None, held=(), late=(), busy=0):
        from .test_pipeline import FakeFetcher

        self.fake = FakeFetcher(routes, status=status)
        self.held = {_index(a) for a in held}
        self.late = {_index(a) for a in late}
        self.busy, self.waiting = busy, 0
        self.in_flight = threading.Event()
        self.release = threading.Event()
        self.lock = threading.Lock()

    def get(self, url, **kw):
        if url in self.held:
            with self.lock:
                self.waiting += 1
                if self.waiting >= self.busy:
                    self.in_flight.set()
            assert self.release.wait(5)
        if url in self.late:
            assert self.in_flight.wait(5)
        with self.lock:
            return self.fake.get(url, **kw)

    def indexes(self) -> set[str]:
        return {c for c in self.fake.calls if c.endswith("-index.htm")}


def _pointers(cfg) -> set[str]:
    return {r["accession"] for r in _manifest(cfg) if r.get("markdown_path")}


def test_abort_with_work_in_flight_stops_submitting_and_writes_the_in_flight(tmp_path,
                                                                             monkeypatch):
    cfg, storage, recs, routes = _filings(tmp_path, "d", 16, filings_md_max_consecutive_errors=2)
    gate = _Gate(routes, status={_index(recs[0].accession): 403, _index(recs[1].accession): 403},
                 held=[r.accession for r in recs[2:]],
                 late=[recs[0].accession, recs[1].accession], busy=2)
    real_commit = pipeline_mod._commit
    committed = []

    def commit(result, **kw):  # the held filings go on once both errors are committed
        outcome = real_commit(result, **kw)
        committed.append(outcome)
        if committed.count("error") == 2:
            gate.release.set()
        return outcome

    monkeypatch.setattr(pipeline_mod, "_commit", commit)
    rep = _universe(cfg, storage, gate, workers=4)
    assert rep.aborted.startswith("aborted after 2 consecutive errors") and "403" in rep.aborted
    assert rep.errors == 2
    requested = gate.indexes()
    # Every filing that was fetched was written: the in-flight work was drained, not dropped.
    assert rep.converted == len(requested) - 2 >= 2
    assert _pointers(cfg) == {r.accession for r in recs[2:] if _index(r.accession) in requested}
    assert len(requested) <= 2 * 4 + 1 < 16  # submitting stopped (the 1999 filing never)
    assert not [t for t in threading.enumerate() if t.name.startswith("filings-md")]


def test_a_worker_raising_is_an_error_of_its_filing_and_the_run_goes_on(tmp_path,
                                                                        monkeypatch):
    from .test_pipeline import FakeFetcher

    cfg, storage, recs, routes = _filings(tmp_path, "d", 5)
    real_work = pipeline_mod._work

    def work(rec, **kw):
        if rec.accession == recs[1].accession:
            raise RuntimeError("worker exploded")
        return real_work(rec, **kw)

    monkeypatch.setattr(pipeline_mod, "_work", work)
    rep = _universe(cfg, storage, FakeFetcher(routes), workers=4)
    assert rep.converted == 5 and rep.errors == 1 and rep.aborted is None
    assert rep.error_items == [{"source": "filings-markdown", "context": recs[1].doc_id,
                                "url": _index(recs[1].accession),
                                "error": "RuntimeError: worker exploded"}]
    assert [t["error"] for t in _trail(cfg)] == ["RuntimeError: worker exploded"]


def test_a_raising_worker_counts_toward_the_abort(tmp_path, monkeypatch):
    from .test_pipeline import FakeFetcher

    cfg, storage, recs, routes = _filings(tmp_path, "d", 12, filings_md_max_consecutive_errors=3)

    def work(rec, **kw):
        raise RuntimeError("worker exploded")

    monkeypatch.setattr(pipeline_mod, "_work", work)
    rep = _universe(cfg, storage, FakeFetcher(routes), workers=2)
    assert rep.aborted and "worker exploded" in rep.aborted
    assert 3 <= rep.errors < 13


@pytest.mark.parametrize("failure", [OSError("disk full"), KeyboardInterrupt()])
def test_a_failed_write_or_an_interrupt_drains_the_in_flight_then_stops(tmp_path, monkeypatch,
                                                                         failure):
    cfg, storage, recs, routes = _filings(tmp_path, "d", 16)
    gate = _Gate(routes, held=[r.accession for r in recs[1:]], late=[recs[0].accession], busy=2)
    real_save = Storage.save_records
    saves = []

    def save(self, records, **kw):
        saves.append([r.accession for r in records])
        if len(saves) == 1:  # the first filing written: its row fails (or Ctrl-C there)
            gate.release.set()
            raise failure
        return real_save(self, records, **kw)

    monkeypatch.setattr(Storage, "save_records", save)
    with pytest.raises(type(failure)):
        _universe(cfg, storage, gate, workers=4)
    monkeypatch.setattr(Storage, "save_records", real_save)
    requested = gate.indexes()
    assert saves[0] == [recs[0].accession]
    # The in-flight filings were written; the one whose save failed was not; nothing queued ran.
    assert _pointers(cfg) == {r.accession for r in recs[1:] if _index(r.accession) in requested}
    assert 3 <= len(requested) <= 2 * 4 < 16
    assert not [t for t in threading.enumerate() if t.name.startswith("filings-md")]
    # The next run redoes the rest: the corpus is whole and its hashes hold.
    from .test_pipeline import FakeFetcher

    rep = _universe(cfg, storage, FakeFetcher(routes), workers=4)
    assert rep.converted == 17 - len(_pointers_before(requested, recs))
    assert verify(cfg, check_hashes=True) == []


def _pointers_before(requested, recs):
    return {r.accession for r in recs[1:] if _index(r.accession) in requested}


def test_a_failed_drain_write_is_logged_and_the_first_failure_raised(tmp_path, monkeypatch,
                                                                     caplog):
    cfg, storage, recs, routes = _filings(tmp_path, "d", 6)
    gate = _Gate(routes, held=[r.accession for r in recs[1:]], late=[recs[0].accession], busy=1)
    saves = []

    def save(self, records, **kw):
        saves.append(records)
        gate.release.set()
        raise OSError(f"disk full #{len(saves)}")

    monkeypatch.setattr(Storage, "save_records", save)
    with pytest.raises(OSError, match="disk full #1"):
        _universe(cfg, storage, gate, workers=4)
    assert len(saves) >= 2  # the in-flight results were still tried
    assert "disk full #2" in caplog.text


def test_the_progress_line_keeps_its_cadence_with_workers(tmp_path, capsys):
    from .test_pipeline import FakeFetcher

    cfg, storage, recs, routes = _filings(tmp_path, "d", 5)
    rep = _universe(cfg, storage, FakeFetcher(routes), workers=4, progress_every=2)
    err = [line for line in capsys.readouterr().err.splitlines()
           if line.startswith("filings-markdown progress")]
    assert [line.split()[2] for line in err] == ["2/6", "4/6", "6/6"]
    assert rep.converted == 6


def test_an_abort_cancels_the_queued_filings(tmp_path, monkeypatch):
    from .test_pipeline import INDEX_1999

    cfg, storage, recs, routes = _filings(tmp_path, "d", 6, filings_md_max_consecutive_errors=2)
    gate = _Gate(routes, status={_index(recs[0].accession): 403, _index(recs[1].accession): 403},
                 held=[r.accession for r in recs[2:]],
                 late=[recs[0].accession, recs[1].accession], busy=2)
    real_cancel = pipeline_mod._Workers._cancel_queued

    def cancel(self):  # the held filings go on once the queued ones are cancelled
        real_cancel(self)
        gate.release.set()

    monkeypatch.setattr(pipeline_mod._Workers, "_cancel_queued", cancel)
    rep = _universe(cfg, storage, gate, workers=4)
    assert rep.aborted and rep.errors == 2
    requested = gate.indexes()
    assert INDEX_1999 not in gate.fake.calls  # queued (or never submitted): never fetched
    assert rep.converted == len(requested) - 2 >= 2
    assert _pointers(cfg) == {r.accession for r in recs[2:] if _index(r.accession) in requested}


# ---- CLI: --workers and the run report ----

def _cli_run(tmp_path, monkeypatch, *extra):
    from company_corpus import cli

    from .test_pipeline import FakeFetcher

    cfg, storage, recs, routes = _filings(tmp_path, "data", 3)
    monkeypatch.setenv("COMPANY_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setattr(pipeline_mod, "Fetcher", lambda config, **_: FakeFetcher(routes))
    rc = cli.main(["--data-dir", str(cfg.data_dir), "filings-markdown", "--ciks", "320193",
                   "--write", *extra])
    report = json.loads((cfg.data_dir / "runs.jsonl").read_text().splitlines()[-1])
    return rc, report


def test_cli_workers_reach_the_run_and_its_report(tmp_path, monkeypatch, capsys):
    made = _spy_executor(monkeypatch)
    rc, report = _cli_run(tmp_path, monkeypatch, "--workers", "2")
    assert rc == 0 and [m for m, _ in made] == [2]
    details = report["details"]["filings_markdown"]
    assert details["workers"] == 2
    assert isinstance(details["wall_seconds"], float) and details["wall_seconds"] >= 0
    out = capsys.readouterr().out
    assert "converted=4 " in out and " workers=2 wall=" in out


def test_cli_workers_default_to_the_config(tmp_path, monkeypatch):
    made = _spy_executor(monkeypatch)
    rc, report = _cli_run(tmp_path, monkeypatch)
    assert rc == 0 and [m for m, _ in made] == [Config().filings_md_workers] == [4]
    assert report["details"]["filings_markdown"]["workers"] == 4


def test_cli_one_worker_is_the_sequential_run(tmp_path, monkeypatch):
    made = _spy_executor(monkeypatch)
    rc, report = _cli_run(tmp_path, monkeypatch, "--workers", "1")
    assert rc == 0 and made == []
    assert report["details"]["filings_markdown"]["workers"] == 1


@pytest.mark.parametrize("bad", ["0", "17", "two"])
def test_cli_refuses_workers_out_of_range(tmp_path, bad, capsys):
    from company_corpus import cli

    with pytest.raises(SystemExit):
        cli.main(["--data-dir", str(tmp_path), "filings-markdown", "--ciks", "320193",
                  "--workers", bad])
    assert "--workers" in capsys.readouterr().err


# ---- a caller's fetcher must be thread-safe with several workers ----

def test_a_caller_fetcher_without_a_throttle_lock_is_refused_with_workers(tmp_path):
    from .test_pipeline import FakeFetcher

    cfg, storage, recs, routes = _filings(tmp_path, "d", 2)
    plain = Fetcher(cfg)  # thread_safe=False: its spacing would not hold across threads
    with pytest.raises(ValueError, match="thread_safe=True.*workers=1"):
        _universe(cfg, storage, plain, workers=4)
    with pytest.raises(ValueError, match="thread_safe=True"):
        _universe(cfg, storage, plain)  # the Config default: 4 workers

    class Undeclared(FakeFetcher):
        thread_safe = None  # an object that does not say it is thread-safe

    with pytest.raises(ValueError, match="thread_safe"):
        _universe(cfg, storage, Undeclared(routes), workers=2)
    assert plain.thread_safe is False and Fetcher(cfg, thread_safe=True).thread_safe is True
    rep = _universe(cfg, storage, Undeclared(routes), workers=1)  # sequential: any fetcher
    assert rep.converted == 3


def test_sec_run_fetcher_is_thread_safe_with_one_sec_bucket():
    f = pipeline_mod.sec_run_fetcher(Config(), workers=4)
    assert f.thread_safe is True
    assert f._throttle_key("https://www.sec.gov/a") == f._throttle_key(
        "https://data.sec.gov/b") != f._throttle_key("https://api.openfigi.com/c")


@pytest.mark.parametrize("overwrite", [False, True])
def test_an_issuer_listed_twice_counts_as_in_a_sequential_run(tmp_path, overwrite):
    # The [True] case pins the --overwrite counters; only [False] exercises the drain (with
    # --overwrite both passes redo every filing whether the first is written or not).
    from .test_pipeline import CIK, FakeFetcher

    reports = {}
    for workers in (1, 4):
        cfg, storage, recs, routes = _filings(tmp_path, f"w{workers}-{overwrite}", 12)
        reports[workers] = markdown_universe([CIK, CIK], config=cfg, storage=storage,
                                             fetcher=FakeFetcher(routes), dry_run=False,
                                             run_id="r1", workers=workers, overwrite=overwrite)
    assert _counters(reports[4]) == _counters(reports[1])
    assert reports[1].converted == (26 if overwrite else 13)
    assert reports[1].skipped == (0 if overwrite else 13)


def test_an_issuer_listed_twice_under_two_spellings_counts_as_in_a_sequential_run(tmp_path):
    """``0000320193`` and ``320193`` are one issuer: the repeat check normalises the CIK."""
    from .test_pipeline import CIK, FakeFetcher

    reports = {}
    for workers in (1, 4):
        cfg, storage, recs, routes = _filings(tmp_path, f"spell{workers}", 12)
        reports[workers] = markdown_universe([CIK, CIK.lstrip("0")], config=cfg,
                                             storage=storage, fetcher=FakeFetcher(routes),
                                             dry_run=False, run_id="r1", workers=workers)
    assert _counters(reports[4]) == _counters(reports[1])
    assert reports[1].converted == 13


def test_results_are_committed_during_a_stretch_of_skipped_filings(tmp_path, monkeypatch):
    """The abort is noticed while walking up-to-date filings, not after the whole stretch."""
    from concurrent.futures import wait as wait_all

    from .test_pipeline import FakeFetcher

    cfg, storage, recs, routes = _filings(tmp_path, "d", 12, filings_md_max_consecutive_errors=2)
    _universe(cfg, storage, FakeFetcher(routes), workers=1)  # all converted: up to date
    for rec in recs[:2]:  # the two newest are redone, and their index pages are now blocked
        row = storage.load_manifest(rec.cik)[rec.doc_id]
        (cfg.data_dir / row.markdown_path).unlink()
    blocked = {_index(r.accession): 403 for r in recs[:2]}
    pools = []
    real_init = pipeline_mod._Workers.__init__

    def init(self, *a, **kw):
        real_init(self, *a, **kw)
        pools.append(self)

    real_up_to_date = pipeline_mod._up_to_date
    calls = []

    def up_to_date(config, rec):
        calls.append(rec.accession)
        if len(calls) == 3:  # the first of the up-to-date stretch: let both errors finish now
            gate.release.set()
            wait_all(list(pools[0]._pending))
        return real_up_to_date(config, rec)

    # Both blocked filings are held until the walk reaches the up-to-date stretch, so neither
    # can finish (and abort the run) a step earlier on a fast scheduler.
    gate = _Gate(routes, status=blocked, held=[r.accession for r in recs[:2]])
    monkeypatch.setattr(pipeline_mod._Workers, "__init__", init)
    monkeypatch.setattr(pipeline_mod, "_up_to_date", up_to_date)
    rep = _universe(cfg, storage, gate, workers=4)
    assert rep.aborted and rep.errors == 2
    assert rep.skipped == 1  # the abort stopped the walk at the next filing


def test_a_second_interrupt_stops_the_workers_at_their_next_request(tmp_path, monkeypatch):
    cfg, storage, recs, routes = _filings(tmp_path, "d", 8)
    gate = _Gate(routes, held=[r.accession for r in recs[1:]], late=[recs[0].accession], busy=2)
    state = {"stopping": False}

    def save(self, records, **kw):  # the first Ctrl-C, while writing the first filing
        state["stopping"] = True
        raise KeyboardInterrupt

    real_wait = pipeline_mod.wait

    def wait(*a, **kw):  # the second Ctrl-C, while waiting for the in-flight filings
        if state["stopping"]:
            raise KeyboardInterrupt
        return real_wait(*a, **kw)

    real_stop = pipeline_mod._CountingFetcher.stop_requests

    def stop_requests(self):  # the held workers go on only once requests are stopped
        real_stop(self)
        gate.release.set()

    monkeypatch.setattr(Storage, "save_records", save)
    monkeypatch.setattr(pipeline_mod, "wait", wait)
    monkeypatch.setattr(pipeline_mod._CountingFetcher, "stop_requests", stop_requests)
    with pytest.raises(KeyboardInterrupt):
        _universe(cfg, storage, gate, workers=4)
    assert gate.release.is_set()
    held = [r for r in recs[1:] if _index(r.accession) in gate.indexes()]
    assert len(held) >= 2
    for rec in held:  # the index page was already sent; nothing after it
        folder = rec.accession.replace("-", "")
        assert [c for c in gate.fake.calls if folder in c] == [_index(rec.accession)]
    assert not [t for t in threading.enumerate() if t.name.startswith("filings-md")]
    assert _pointers(cfg) == set()


def test_a_stopped_counting_fetcher_sends_nothing():
    inner = _Inner()
    inner.get = lambda url, **_: pytest.fail("a request was sent after the stop")
    http = _CountingFetcher(inner, MarkdownReport())
    http.stop_requests()
    with pytest.raises(pipeline_mod.RunInterrupted):
        http.get("https://www.sec.gov/x")
    assert http._report.requests == 0


class _Throttled(_Session):
    """Answers 429 (``Retry-After: 0``) to the first request of each URL, then 200."""

    def __init__(self):
        super().__init__()
        self.seen: set[str] = set()

    def get(self, url, **kw):
        resp = super().get(url, **kw)
        with self._lock:
            first = url not in self.seen
            self.seen.add(url)
        if first:
            resp.status_code = 429
            resp.headers["Retry-After"] = "0"
        return resp


def test_a_retry_goes_through_the_shared_throttle_again(monkeypatch):
    delay = 0.02
    monkeypatch.setattr(Config, "min_delay_seconds", property(lambda self: delay))
    monkeypatch.setattr(pipeline_mod, "Fetcher",
                        lambda config, **kw: _Stamped(config, session=_Throttled(), **kw))
    f = pipeline_mod.sec_run_fetcher(Config(), workers=4)
    counter = iter(range(100))
    lock = threading.Lock()

    def get():
        with lock:
            n = next(counter)
        assert f.get(f"https://www.sec.gov/Archives/{n}").status_code == 200

    _hammer(4, 3, get)
    released = sorted(f.released)
    assert len(released) == 24 == len(f.session.sent)  # 12 URLs, each a 429 then a 200
    assert min(b - a for a, b in zip(released, released[1:], strict=False)) >= delay - 1e-6


def test_limit_counts_filings_still_in_flight(tmp_path, monkeypatch):
    cfg, storage, recs, routes = _filings(tmp_path, "d", 12)
    gate = _Gate(routes, held=[r.accession for r in recs] + ["0000912057-99-010244"])
    real_drain = pipeline_mod._Workers.drain

    def drain(self):  # every filing submitted is still in flight when the walk ends
        assert len(self) == 3 and not gate.indexes()
        gate.release.set()
        real_drain(self)

    monkeypatch.setattr(pipeline_mod._Workers, "drain", drain)
    rep = _universe(cfg, storage, gate, workers=4, limit=3)
    assert rep.converted == 3 and rep.left_by_limit == 10
    assert gate.indexes() == {_index(r.accession) for r in recs[:3]}
