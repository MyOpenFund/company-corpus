from __future__ import annotations

import json

import pyarrow.parquet as pq
import pytest

from company_corpus.config import Config
from company_corpus.open10k import index
from company_corpus.open10k.hub import DataFileError, Hub
from company_corpus.open10k.plan import make_plan, members_of
from company_corpus.storage import Storage

from .conftest import GONE, FakeSession, World, doc

A = "0000000101-05-000001"


def test_requests_are_anonymous_and_pinned(tmp_path):
    config = Config(data_dir=tmp_path, contact="someone@example.com")
    hub = Hub(config, session=FakeSession())
    sent = " ".join(hub.session.headers.values())
    assert "someone" not in sent and "corpus" not in sent.lower() and "@" not in sent
    for url in (hub.tree_url(), hub.url("data/x.parquet")):
        assert f"/{config.open_10k_revision}" in url and "/main" not in url
    assert f"/{config.open_10k_tokenizer_revision}/" in hub.tokenizer_url()


@pytest.mark.parametrize("name", ["open_10k_revision", "open_10k_tokenizer_revision"])
@pytest.mark.parametrize("value", ["main", "v1.1", "db0a454", ""])
def test_only_a_full_commit_is_a_revision(name, value):
    with pytest.raises(ValueError, match=name):
        Config(**{name: value})


@pytest.mark.parametrize("kw", [
    {"open_10k_forms": ("20-F",)}, {"open_10k_forms": ()},
    {"open_10k_restore_max_tries": -1}, {"open_10k_restore_max_tries": True},
    {"open_10k_compare_min_share": 1.1}, {"open_10k_compare_min_share": "0.9"},
    {"open_10k_compare_min_recall": -0.1}, {"open_10k_exhibit_types": ("EX-",)},
    {"open_10k_acceptance_hours": ("22:00", "06:00")}, {"open_10k_acceptance_hours": ("x", "y")},
    {"open_10k_name_max_age_days": -1}, {"open_10k_max_consecutive_errors": 0}, {"open_10k_compare_min_recall": 1.5},
    {"open_10k_tokenizer_sha256": "abc"}])
def test_bad_parameters_are_refused(kw):
    with pytest.raises(ValueError, match=next(iter(kw))):
        Config(**kw)


def test_download_checks_and_keeps_nothing_bad(world):
    w = world([[doc(A, GONE)]])
    f = w.hub.files()[0]
    good = w.session.routes[w.hub.url(f.name)]
    dest = w.config.open_10k_dir / "f.parquet"
    for body in (good[:-10], good[:-1] + b"?", good + b"x"):
        w.session.routes[w.hub.url(f.name)] = body
        with pytest.raises(DataFileError):
            w.hub.download(f, dest)
        assert not list(dest.parent.glob("f.parquet*"))
    w.session.routes[w.hub.url(f.name)] = good
    w.hub.download(f, dest)
    assert dest.read_bytes() == good


def test_a_full_disk_is_said_before_the_download(world, monkeypatch):
    w = world([[doc(A, GONE)]])
    f = w.hub.files()[0]
    monkeypatch.setattr("company_corpus.open10k.hub._free_bytes", lambda p: 10)
    with pytest.raises(DataFileError, match="free"):
        w.hub.download(f, w.config.open_10k_dir / "f.parquet")
    assert w.downloads() == []


def test_the_index_has_no_text_and_is_built_once(world):
    w = world([[doc(A, GONE), doc(A, GONE, seq=2, type_="EX-21", text="Sub Ltd")], [doc("0000000101-06-000001", GONE)]])
    w.index()
    files = sorted(index.index_dir(w.config).glob("*.parquet"))
    assert [f.name for f in files] == ["00000.parquet", "00001.parquet"]
    t = pq.read_table(files[0])
    assert "tokens" not in t.column_names and t["row"].to_pylist() == [0, 1]
    before = [f.stat().st_mtime_ns for f in files]
    (index.index_dir(w.config) / "00001.parquet.tmp").write_bytes(b"half")
    w.index()
    assert [f.stat().st_mtime_ns for f in files] == before


def test_a_file_list_or_an_index_with_a_gap_is_refused(world):
    w = world([[doc(A, GONE)], [doc("0000000101-06-000001", GONE)]])
    listing = json.loads(w.session.routes[w.hub.tree_url()])
    w.session.routes[w.hub.tree_url()] = json.dumps(listing[:1]).encode()
    with pytest.raises(DataFileError, match="not complete"):
        w.hub.files()
    w.session.routes[w.hub.tree_url()] = json.dumps(listing).encode()
    w.index()
    index.index_file(w.config, 1).unlink()
    with pytest.raises(index.IndexMismatch, match="not indexed"):
        make_plan(w.config, Storage(w.config), members_of([GONE]), data_files=w.hub.files())


def test_an_index_that_fails_leaves_no_file(world):
    w = world([[doc(A, GONE)]])
    with pytest.raises(Exception):
        index.build_index(w.hub, w.config, source=lambda f: str(w.tmp / "absent.parquet"))
    assert not list(index.index_dir(w.config).glob("0*.parquet"))


def test_world_is_a_world(world):
    assert isinstance(world([[doc(A, GONE)]]), World)
