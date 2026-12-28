from __future__ import annotations

import csv
import json
from datetime import date

import pytest

from company_corpus.config import Config
from company_corpus.filings_md.assemble import assemble_filing
from company_corpus.filings_md.convert import Converted
from company_corpus.filings_md.index import SourceDoc
from company_corpus.models import FilingRecord
from company_corpus.open10k.compare import (Compared, CompareReport, _judge, compare_corpora, words,
                                            write_report)
from company_corpus.storage import Storage, text_sha256

from .conftest import GONE, ten_k

ACC = "0000000101-05-000001"


def put(root, text, *, dataset=None, day=date(2005, 3, 1), acc=ACC, exhibit="Exhibit words"):
    config = Config(data_dir=root)
    storage = Storage(config)
    rec = FilingRecord(cik=GONE, form_type="A1", sec_form="10-K", accession=acc, filing_date=day)
    docs = [(SourceDoc("main.txt", "10-K", "", "", 1), Converted(text, 0, 0, 1.0), b""),
            (SourceDoc("ex.txt", "EX-10", "", "", 2), Converted(exhibit, 0, 0, 1.0), b"")]
    md, side = assemble_filing(docs, form="10-K", title="t", min_word_ratio=0.98)
    folder = storage.raw_dir_for(rec)
    folder.mkdir(parents=True, exist_ok=True)
    for name, body, field in ((f"{rec.doc_id}.md", md, "markdown"),
                              (f"{rec.doc_id}.sections.json", json.dumps(side), "sections")):
        (folder / name).write_text(body, newline="")
        setattr(rec, f"{field}_path", str((folder / name).relative_to(root)))
        setattr(rec, f"{field}_sha256", text_sha256(body))
    rec.sources = [{"seq": 1, "name": "main.txt", "kept": "markdown",
                    **({"dataset": dataset} if dataset else {})}]
    storage.save_records([rec], dry_run=False)
    return config


@pytest.fixture
def both(tmp_path):
    def go(a, b, **kw):
        put(tmp_path / "ours", a)
        put(tmp_path / "theirs", b, dataset="d@1", **kw)
        return compare_corpora(ours=Config(data_dir=tmp_path / "ours"),
                               dataset=Config(data_dir=tmp_path / "theirs"))
    return go


def test_words_ignore_markup_and_placement():
    a = words("# **Net** sales\n\n| $ | 1,234.5 | (12) | % |\n| --- | --- |\n[Item](#x) \\_company's\\_")
    assert a == words("Net sales $1,234.5 (12)% Item company's")


def test_the_same_text_opens_the_gate(both):
    rep = both(ten_k(2005), ten_k(2005), exhibit="Other exhibit altogether")
    row, = rep.rows
    assert rep.gate and row.ours_found == row.dataset_found == 1.0
    assert row.items_both == 4 and row.lowest_item_found == 1.0


def test_half_a_text_closes_it(both):
    whole = ten_k(2005)
    rep = both(whole, whole[:len(whole) // 2])
    assert not rep.gate and rep.rows[0].ours_found < 0.6
    assert "Item 8" in rep.rows[0].items_only_ours


def test_one_other_date_closes_it(both):
    rep = both(ten_k(2005), ten_k(2005), day=date(2005, 3, 2))
    assert not rep.gate and "1 filing date(s) differ" in rep.reasons


def test_an_item_gone_is_seen_under_a_high_total(both):
    text = ten_k(2005)
    rep = both(text, text.replace("Item 7. Management", "Management"))
    assert rep.rows[0].items_only_ours == "Item 7"


def test_nothing_in_common_is_not_an_agreement(tmp_path):
    a = put(tmp_path / "a", ten_k(2005))
    b = put(tmp_path / "b", ten_k(2005), dataset="d@1", acc="0000000101-05-000009")
    rep = compare_corpora(ours=a, dataset=b)
    assert (rep.gate, rep.only_ours, rep.only_dataset) == (False, 1, 1)


def test_only_sec_texts_are_ours(tmp_path):
    a = put(tmp_path / "a", ten_k(2005), dataset="d@1")
    assert compare_corpora(ours=a, dataset=a).rows == []


def test_an_unreadable_filing_is_named(tmp_path):
    a = put(tmp_path / "a", ten_k(2005))
    b = put(tmp_path / "b", ten_k(2005), dataset="d@1")
    next((tmp_path / "b" / "raw").rglob("*.md")).unlink()
    rep = compare_corpora(ours=a, dataset=b)
    assert not rep.gate and ACC in rep.unreadable[0]


def test_a_text_of_ours_without_words_closes_it(both):
    rep = both("| | |", ten_k(2005))
    assert not rep.gate and any("no word" in r for r in rep.reasons)


def test_one_dataset_text_without_words_among_others_closes_it(tmp_path):
    for n in range(1, 4):
        acc = f"0000000101-05-00000{n}"
        a = put(tmp_path / "a", ten_k(2005), acc=acc)
        b = put(tmp_path / "b", "| | |" if n == 1 else ten_k(2005), acc=acc, dataset="d@1")
    rep = compare_corpora(ours=a, dataset=b)
    assert not rep.gate and rep.reasons[0] == "1 filing(s) have no word in a main document"


def test_a_damaged_manifest_is_not_an_absence(tmp_path):
    a = put(tmp_path / "a", ten_k(2005))
    b = put(tmp_path / "b", ten_k(2005), dataset="d@1")
    with a.manifest_file(GONE).open("a") as fh:
        fh.write('{"doc_id": "cut')
    rep = compare_corpora(ours=a, dataset=b)
    assert not rep.gate and len(rep.unreadable) == 1


def test_report_files(both, tmp_path):
    rep = both(ten_k(2005), ten_k(2005))
    a, b = write_report(rep, tmp_path / "out")
    row, = csv.DictReader(a.open())
    assert row["accession"] == ACC and json.loads(b.read_text())["periods"][0]["filings"] == 1


@pytest.mark.parametrize("cut, is_open", [(0, True), (1, True), (2, False), (4, False)])
def test_nine_filings_in_ten_must_hold_our_words(tmp_path, cut, is_open):
    whole = ten_k(2005)
    for n in range(10):
        acc = f"0000000101-05-00000{n}"
        a = put(tmp_path / "a", whole, acc=acc)
        b = put(tmp_path / "b", whole[:len(whole) // 5] if n < cut else whole, acc=acc, dataset="d@1")
    rep = compare_corpora(ours=a, dataset=b)
    assert rep.gate is is_open and rep.share_reaching == (10 - cut) / 10
    assert rep.periods[0]["share_reaching"] == rep.share_reaching
    assert rep.reasons == ([] if is_open else [
        f"only {10 - cut} of 10 filings have 0.98 of our words found (at least 90% asked)"])
    _, summary = write_report(rep, tmp_path / "out")
    assert json.loads(summary.read_text())["share_reaching"] == rep.share_reaching


def test_the_share_asked_is_the_dataset_config_s(tmp_path):
    whole = ten_k(2005)
    for n in range(4):
        acc = f"0000000101-05-00000{n}"
        a = put(tmp_path / "a", whole, acc=acc)
        b = put(tmp_path / "b", whole if n else whole[:len(whole) // 5], acc=acc, dataset="d@1")
    assert not compare_corpora(ours=a, dataset=b).gate
    b.open_10k_compare_min_share = 0.75
    assert compare_corpora(ours=a, dataset=b).gate


def test_an_unknown_share_of_words_does_not_reach_it():
    rows = [Compared(cik=GONE, accession=ACC, form="10-K", ours_date="2005-03-01",
                     dataset_date="2005-03-01", text_exact=True, ours_words=10, dataset_words=10,
                     ours_found=found, dataset_found=1.0, items_both=1, items_only_ours="",
                     items_only_dataset="", lowest_item="", lowest_item_found=None)
            for found in (1.0, 1.0, 1.0, None)]
    report = CompareReport(rows=rows)
    _judge(report, 0.98, 0.9)
    assert not report.gate and report.share_reaching == 0.75
