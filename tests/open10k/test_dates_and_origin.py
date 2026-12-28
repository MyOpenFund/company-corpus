"""Hour of filing, name on the filing day, origin of a text."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone

import pytest

from company_corpus.completeness import build_matrix
from company_corpus.config import Config
from company_corpus.known_at import filing_known_at
from company_corpus.models import DATASET_ATTRIBUTIONS, FilingRecord
from company_corpus.open10k.sec_archive import SecArchive
from company_corpus.source_codes import is_local_source
from company_corpus.storage import Storage
from company_corpus.taxonomy import FormType
from company_corpus.vocabulary import SEC_PROVENANCES

CIK = "0000000101"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def rec(**kw):
    base = dict(cik=CIK, form_type="A1", sec_form="10-K", accession="0000000101-05-000001",
                filing_date=date(2005, 7, 1))
    return FilingRecord(**{**base, **kw})


def archive(tmp_path, *, stamps, former=(), name="Newname Inc", page=None):
    d = tmp_path / "raw" / CIK / "submissions"
    d.mkdir(parents=True)
    body = {"name": name, "formerNames": list(former), "filings": {
        "recent": {"accessionNumber": list(stamps), "acceptanceDateTime": list(stamps.values())},
        "files": [{"name": f"CIK{CIK}-submissions-001.json"}] if page else []}}
    files = {f"CIK{CIK}.json": body}
    if page:
        files[f"CIK{CIK}-submissions-001.json"] = {
            "accessionNumber": list(page), "acceptanceDateTime": list(page.values())}
    for n, b in files.items():
        text = json.dumps(b)
        (d / n).write_text(text)
        (d / f"{n}.meta.json").write_text(json.dumps({
            "fetched_at": "2026-11-01T00:00:00+00:00", "url": f"https://data.sec.gov/submissions/{n}",
            "sha256": hashlib.sha256(text.encode()).hexdigest()}))
    return d


def test_known_at_uses_the_acceptance_time_when_known():
    at, basis = filing_known_at(rec(accepted_at="2005-07-01T17:05:00-04:00"), Config(), now=NOW)
    assert (at.isoformat(), basis) == ("2005-07-01T21:05:00+00:00", "acceptance")


@pytest.mark.parametrize("day, expected", [
    (date(2005, 7, 1), "2005-07-02T03:59:59+00:00"), (date(2005, 1, 3), "2005-01-04T04:59:59+00:00")])
def test_known_at_without_an_hour_is_the_end_of_the_filing_day(day, expected):
    at, basis = filing_known_at(rec(filing_date=day), Config(), now=NOW)
    assert (at.isoformat(), basis) == (expected, "filing_day_end")


def test_known_at_without_a_date_is_unknown():
    assert filing_known_at(rec(filing_date=None), Config(), now=NOW) == (None, None)


@pytest.mark.parametrize("stamp, day, expected", [
    ("2005-07-01T21:05:00.000Z", date(2005, 7, 1), "2005-07-01T17:05:00-04:00"),
    ("1999-03-30T15:00:00.000Z", date(1999, 3, 30), "1999-03-30T10:00:00-05:00"),
    ("2005-07-01T22:30:00.000Z", date(2005, 7, 5), "2005-07-01T18:30:00-04:00"),  # long week-end
    ("2001-01-02T05:00:00.000Z", date(2001, 1, 2), None),  # midnight in New York
    ("1999-03-30T00:00:00.000Z", date(1999, 3, 30), None),  # midnight UTC: the evening before
    ("2001-07-02T05:30:00.000Z", date(2001, 7, 2), None),  # EDGAR is closed
    ("2005-07-02T02:30:00.000Z", date(2005, 7, 1), None),  # 22:30
    ("2005-06-30T15:00:00.000Z", date(2005, 7, 1), None),  # the day before, in the morning
    ("2005-06-01T22:30:00.000Z", date(2005, 7, 1), None),  # a month before
    ("2005-07-03T15:00:00.000Z", date(2005, 7, 1), "2005-07-03T11:00:00-04:00"),  # later: kept
    ("2005-07-02T05:30:00.000Z", date(2005, 7, 1), "2005-07-02T01:30:00-04:00"),
    (None, date(2005, 7, 1), None)])
def test_a_doubtful_hour_never_makes_a_filing_public_earlier(tmp_path, stamp, day, expected):
    archive(tmp_path, stamps={"a": stamp})
    got = SecArchive(Config(data_dir=tmp_path)).accepted_at(CIK, "a", day)
    assert got == expected
    if stamp and expected is None:  # the end of the filing day is used, later than the stamp
        known, _ = filing_known_at(rec(filing_date=day), Config(), now=NOW)
        assert known >= datetime.fromisoformat(stamp)


def test_older_pages_unlisted_filings_and_the_ones_asked_for(tmp_path):
    archive(tmp_path, stamps={"new": "2005-07-01T21:05:00.000Z"}, page={"old": "1999-03-30T15:00:00.000Z"})
    a = SecArchive(Config(data_dir=tmp_path), accessions={"old"})
    assert a.accepted_at(CIK, "old", date(1999, 3, 30)) == "1999-03-30T10:00:00-05:00"
    assert a.accepted_at(CIK, "new", date(2005, 7, 1)) is None
    assert a.accepted_at(CIK, "absent", date(2005, 7, 1)) is None


def test_no_archive_or_a_damaged_one_gives_nothing(tmp_path):
    a = SecArchive(Config(data_dir=tmp_path))
    assert a.accepted_at(CIK, "a", date(2005, 7, 1)) is None and a.name(CIK, date(2005, 1, 1)) is None
    d = archive(tmp_path, stamps={"a": "2005-07-01T21:05:00.000Z"})
    (d / f"CIK{CIK}.json").write_text("{}")
    a = SecArchive(Config(data_dir=tmp_path))
    assert a.accepted_at(CIK, "a", date(2005, 7, 1)) is None
    assert a.current_name(CIK) is None and a.corrupt == [CIK]


def test_the_name_is_the_one_of_the_day(tmp_path):
    archive(tmp_path, stamps={}, former=[
        {"name": "Second Corp", "from": "2008-01-01T00:00:00.000Z", "to": "2012-06-30T00:00:00.000Z"},
        {"name": "First Corp", "from": "2005-02-01T00:00:00.000Z", "to": "2007-05-31T00:00:00.000Z"}])
    a = SecArchive(Config(data_dir=tmp_path))
    assert a.name(CIK, date(1999, 3, 1)) is None  # before the first window: unknown
    assert a.name(CIK, date(2006, 3, 1)) == "First Corp"
    assert a.name(CIK, date(2007, 9, 1)) is None  # in a gap
    assert a.name(CIK, date(2010, 3, 1)) == "Second Corp"
    assert a.name(CIK, date(2020, 3, 1)) == "Newname Inc" == a.current_name(CIK)


def test_a_company_never_renamed_keeps_its_name(tmp_path):
    archive(tmp_path, stamps={})
    assert SecArchive(Config(data_dir=tmp_path)).name(CIK, date(1999, 3, 1)) == "Newname Inc"


def test_markdown_source_says_where_the_text_comes_from():
    md = dict(markdown_path="a.md", markdown_sha256="0" * 64)
    ours = [{"seq": 1, "name": "x.htm", "kept": "markdown", "sha256": "1"}]
    theirs = [{"seq": 2, "name": "e", "kept": "skipped", "dataset": "d@1"},
              {"seq": 1, "name": "x", "kept": "markdown", "dataset": "d@1"}]
    assert rec().markdown_source is None and rec(sources=theirs).markdown_source is None
    assert rec(**md).markdown_source == "sec" == rec(**md, sources=ours).markdown_source
    assert rec(**md, sources=theirs).markdown_source == "d@1"
    assert "markdown_source" not in rec(**md, sources=ours).to_row()
    row = rec(**md, sources=theirs).to_row()
    assert row["markdown_source"] == "d@1"
    assert FilingRecord.from_row(row).to_row() == row


def test_codes_are_declared():
    assert "kl3m_edgar_10k" in SEC_PROVENANCES and is_local_source("open_10k")


def test_an_amendment_is_not_the_annual_report(tmp_path):
    storage = Storage(Config(data_dir=tmp_path))
    storage.save_records([rec(sec_form="10-K/A")], dry_run=False)
    row, = build_matrix([CIK], [2005], [FormType.A1], storage=storage)
    assert row["discovered"] == 0 and row["status"] != "ok"
    storage.save_records([rec(accession="0000000101-05-000002")], dry_run=False)
    row, = build_matrix([CIK], [2005], [FormType.A1], storage=storage)
    assert row["discovered"] == 1


DATASET = "kl3m-data-edgar-10-k@" + "a" * 40


def document(seq, kept="markdown", **kw):
    return {"seq": seq, "kept": kept, "dataset": DATASET, **kw}


@pytest.mark.parametrize("sources, exact", [
    ([document(1, text_exact=True), document(2, kept="skipped", text_exact=None)], True),
    ([document(1, text_exact=True), document(2, text_exact=False)], False),
    ([document(1, text_exact=True), document(2)], False),  # not said: not proven
    ([document(1, text_exact="true")], False)])
def test_the_row_says_if_the_text_is_proven_and_whom_to_credit(sources, exact):
    row = rec(markdown_path="x.md", markdown_sha256="0" * 64, sources=sources).to_row()
    assert (row["markdown_source"], row["text_exact"]) == (DATASET, exact)
    assert row["attribution"] == "KL3M Data Project, ALEA Institute, CC BY 4.0"
    assert FilingRecord.from_row(row).to_row() == row


def test_our_own_text_says_nothing_of_a_dataset():
    ours = rec(markdown_path="x.md", markdown_sha256="0" * 64, sources=[{"seq": 1, "kept": "markdown"}])
    for r in (ours, rec()):
        assert not {"markdown_source", "text_exact", "attribution"} & r.to_row().keys()


def test_a_dataset_without_a_known_credit_is_named_all_the_same():
    row = rec(markdown_path="x.md", markdown_sha256="0" * 64,
              sources=[{"seq": 1, "kept": "markdown", "dataset": "other@1"}]).to_row()
    assert (row["markdown_source"], row["text_exact"]) == ("other@1", False) and "attribution" not in row


def test_every_dataset_that_can_be_imported_has_its_credit():
    assert Config().open_10k_dataset.rpartition("/")[2] in DATASET_ATTRIBUTIONS
