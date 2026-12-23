"""Corrupt-line quarantine and durable record writes (TASK-52.3, deep review DI-M2, DI-M3).

A line the readers cannot parse is skipped so one torn line never takes down an issuer; but
the next write of that file used to drop it for good. It is now copied, as found, to a
``<file>.corrupt`` sidecar before the file is rewritten, counted, and reported by ``verify``.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import date

import pytest

from company_corpus import storage as storage_mod
from company_corpus.models import FilingRecord
from company_corpus.storage import Storage
from company_corpus.taxonomy import FormType
from company_corpus.verify import verify

TORN = '{"doc_type": "A1", "accession": "0000320193-23-0001'


def _rec(accession: str = "0000320193-23-000106", **kw) -> FilingRecord:
    return FilingRecord(cik="320193", form_type=FormType.A1, sec_form="10-K",
                        accession=accession, filing_date=date(2023, 11, 3), **kw)


def _tear(path, *, extra: str = TORN) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join([lines[0], extra, *lines[1:]]) + "\n", encoding="utf-8")


def _sidecar(path):
    return path.with_name(path.name + ".corrupt")


def _kept(path) -> list[str]:
    """The lines set aside for ``path``, as found."""
    return [json.loads(x)["line"] for x in
            _sidecar(path).read_text(encoding="utf-8").splitlines()]


def test_a_torn_manifest_line_is_kept_aside_before_the_rewrite(config):
    st = Storage(config)
    st.save_records([_rec(), _rec("0000320193-22-000108")], dry_run=False)
    path = config.manifest_file("320193")
    _tear(path)

    with pytest.warns(UserWarning, match="unparseable manifest row"):
        stats = st.save_records([_rec("0000320193-24-000123")], dry_run=False)

    assert stats.quarantined == 1
    assert TORN not in path.read_text(encoding="utf-8")
    assert _kept(path) == [TORN]
    assert len(st.load_manifest("320193")) == 3


def test_reading_alone_and_a_dry_run_write_nothing_aside(config):
    st = Storage(config)
    st.save_records([_rec(), _rec("0000320193-22-000108")], dry_run=False)
    path = config.manifest_file("320193")
    _tear(path)
    with pytest.warns(UserWarning):
        st.load_manifest("320193")
    with pytest.warns(UserWarning):
        stats = st.save_records([_rec("0000320193-24-000123")], dry_run=True)
    assert stats.quarantined == 1, "a dry run says what it would set aside"
    assert not _sidecar(path).exists()
    assert TORN in path.read_text(encoding="utf-8")


def test_an_unchanged_save_leaves_the_torn_line_in_place(config):
    """No rewrite, no loss: the line stays where it is until a write would drop it."""
    st = Storage(config)
    st.save_records([_rec(), _rec("0000320193-22-000108")], dry_run=False)
    path = config.manifest_file("320193")
    _tear(path)
    with pytest.warns(UserWarning):
        stats = st.save_records([_rec()], dry_run=False)
    assert stats.quarantined == 0
    assert TORN in path.read_text(encoding="utf-8")
    assert not _sidecar(path).exists()


def test_two_torn_lines_over_two_runs_both_stay_in_the_sidecar(config):
    st = Storage(config)
    st.save_records([_rec(), _rec("0000320193-22-000108")], dry_run=False)
    path = config.manifest_file("320193")
    _tear(path)
    with pytest.warns(UserWarning):
        st.save_records([_rec("0000320193-24-000123")], dry_run=False)
    second = '{"doc_type": "A1", "acc'
    _tear(path, extra=second)
    with pytest.warns(UserWarning):
        st.save_records([_rec("0000320193-25-000079")], dry_run=False)
    assert _kept(path) == [TORN, second]
    # A clean file sets nothing more aside on the next write.
    st.save_records([_rec("0000320193-26-000001")], dry_run=False)
    assert _kept(path) == [TORN, second]


def test_a_torn_table_line_is_kept_aside_before_the_merge(config):
    st = Storage(config)
    row = {"entity_id": "0000320193", "source": "sec", "period_end": "2019-12-31",
           "frequency": "annual", "basis": None, "kind": "reported",
           "concept": "assets", "value": 1, "unit": "USD"}
    st.write_financials_table("320193", [row])
    path = config.financials_dir / "0000320193.jsonl"
    torn = '{"entity_id": "032019'
    path.write_text(path.read_text(encoding="utf-8") + torn + "\n", encoding="utf-8")
    with pytest.warns(UserWarning, match="unparseable table row"):
        st.write_financials_table("320193", [{**row, "period_end": "2020-12-31", "value": 2}])
    assert torn not in path.read_text(encoding="utf-8")
    assert _kept(path) == [torn]


def test_verify_reports_a_sidecar(config):
    st = Storage(config)
    st.save_records([_rec(), _rec("0000320193-22-000108")], dry_run=False)
    path = config.manifest_file("320193")
    _tear(path)
    with pytest.warns(UserWarning):
        st.save_records([_rec("0000320193-24-000123")], dry_run=False)
    found = [f for f in verify(config) if f.kind == "quarantined-lines"]
    assert len(found) == 1 and "1 line" in found[0].detail


def _count_fsyncs(monkeypatch) -> list[int]:
    calls: list[int] = []
    real = storage_mod._full_fsync
    monkeypatch.setattr(storage_mod, "_full_fsync", lambda fd: (calls.append(fd), real(fd)))
    return calls


def test_records_and_tables_are_written_durably_by_default(config, monkeypatch):
    calls = _count_fsyncs(monkeypatch)
    st = Storage(config)
    st.save_records([_rec()], dry_run=False)
    assert len(calls) == 2, "the file, then its directory"
    st.write_financials_table("320193", [{"entity_id": "0000320193", "source": "sec",
                                          "period_end": "2019-12-31", "frequency": "annual",
                                          "basis": None, "kind": "reported",
                                          "concept": "assets", "value": 1, "unit": "USD"}])
    assert len(calls) == 4


def test_durable_records_can_be_turned_off(config, monkeypatch):
    calls = _count_fsyncs(monkeypatch)
    st = Storage(dataclasses.replace(config, durable_records=False))
    st.save_records([_rec()], dry_run=False)
    assert calls == []


def test_the_sidecar_is_valid_jsonl_of_what_was_found(config):
    st = Storage(config)
    st.save_records([_rec(), _rec("0000320193-22-000108")], dry_run=False)
    path = config.manifest_file("320193")
    _tear(path)
    with pytest.warns(UserWarning):
        st.save_records([_rec("0000320193-24-000123")], dry_run=False)
    entries = [json.loads(x) for x in _sidecar(path).read_text(encoding="utf-8").splitlines()]
    assert entries[0]["line"] == TORN and entries[0]["lineno"] == 2
    assert entries[0]["file"].endswith("0000320193.jsonl") and entries[0]["at"]
