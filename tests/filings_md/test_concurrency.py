"""filings-markdown with several workers: one SEC budget, one writer, sequential semantics."""
from __future__ import annotations

import threading
import time

import requests

from company_corpus.config import Config
from company_corpus.filings_md import pipeline as pipeline_mod
from company_corpus.filings_md.pipeline import MarkdownReport, _CountingFetcher
from company_corpus.http import Fetcher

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
    f = pipeline_mod._run_fetcher(Config(), workers=4)
    assert built["thread_safe"] is True
    _hammer(4, 5, lambda: f.get("https://www.sec.gov/Archives/x"))
    released = sorted(f.released)
    assert len(released) == 20
    gaps = [b - a for a, b in zip(released, released[1:], strict=False)]
    assert min(gaps) >= delay - 1e-6
    sent = sorted(f.session.sent)  # as the session saw them: the spacing holds, give or take
    assert min(b - a for a, b in zip(sent, sent[1:], strict=False)) >= delay / 2


def test_the_connection_pool_grows_with_the_workers():
    def pool(workers):
        session = pipeline_mod._run_fetcher(Config(), workers=workers).session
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
