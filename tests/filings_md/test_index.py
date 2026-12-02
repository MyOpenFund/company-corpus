from pathlib import Path

import pytest

from company_corpus.filings_md import (
    FilingIndexError, SourceDoc, needs_complete_submission, parse_index_page, sgml_documents,
    text_documents)

FIX = Path(__file__).parent.parent / "fixtures" / "filings_md"
BASE = "https://www.sec.gov/Archives/edgar/data/789019/000095017024087843"


def _index(name):
    return parse_index_page((FIX / name).read_text(), base_url=BASE)


def test_parse_keeps_every_row_including_excluded():
    names = [d.name for d in _index("index_2024.htm")]
    assert "R1.htm" in names and "FilingSummary.xml" in names and "logo.jpg" in names
    assert len(names) == 12


def test_selects_primary_then_text_exhibits_in_order():
    docs = text_documents(_index("index_2024.htm"), primary_type="10-K")
    assert [d.type for d in docs] == ["10-K", "EX-10.1", "EX-10.2", "EX-13", "EX-21", "EX-31.1", "EX-32"]
    assert all(d.url.startswith(BASE + "/") for d in docs)
    assert docs[0].url == f"{BASE}/exco-10k_20240630.htm"
    assert docs[0].sequence == 1


def test_primary_is_first_even_when_listed_later():
    docs = [SourceDoc("ex.htm", "EX-13", "", "u/ex.htm", 1),
            SourceDoc("b.htm", "10-K", "", "u/b.htm", 5),
            SourceDoc("a.htm", "10-K", "", "u/a.htm", 3)]
    assert [d.name for d in text_documents(docs, primary_type="10-K")] == ["a.htm", "ex.htm", "b.htm"]


def test_old_index_needs_complete_submission():
    docs = _index("index_1999.htm")
    assert [d.type for d in docs] == ["10-K", "EX-13", "EX-27"]
    assert needs_complete_submission(docs) is True
    assert needs_complete_submission(_index("index_2024.htm")) is False


def test_excludes_r_pages_xbrl_images_index():
    names = {d.name for d in text_documents(_index("index_2024.htm"), primary_type="10-K")}
    for bad in ("R1.htm", "logo.jpg", "exco-20240630.xsd", "exco-20240630_lab.xml", "FilingSummary.xml"):
        assert bad not in names
    extra = [SourceDoc("0001-index.htm", "", "", "u", 0), SourceDoc("r12.htm", "XML", "", "u", 9),
             SourceDoc("report.htm", "EX-101.INS", "", "u", 9), SourceDoc("x.htm", "GRAPHIC", "", "u", 9),
             SourceDoc("a.htm", "10-K", "", "u", 1)]
    assert [d.name for d in text_documents(extra, primary_type="10-K")] == ["a.htm"]
    # a name merely containing r1 is not an R page
    assert [d.name for d in text_documents([SourceDoc("barr1.htm", "10-K", "", "u", 1)],
                                           primary_type="10-K")] == ["barr1.htm"]


def test_sgml_only_filing_split():
    raw = (FIX / "sgml_1999.txt").read_text()
    out = sgml_documents(raw)
    assert [d.type for d, _ in out] == ["10-K", "EX-13", "EX-27"]
    assert [d.sequence for d, _ in out] == [1, 2, 3]
    assert [d.name for d, _ in out] == ["doc1.txt", "ex13.txt", "doc3.txt"]
    assert out[1][0].description == "ANNUAL REPORT TO SHAREHOLDERS"
    assert out[0][1] == b"<HTML><BODY>Annual report body.</BODY></HTML>"
    assert out[1][1] == b"Plain text exhibit.\nSecond line."
    assert [d.type for d in text_documents([d for d, _ in out], primary_type="10-K")] == [
        "10-K", "EX-13", "EX-27"]


def test_no_text_document_raises():
    docs = _index("index_xml_only.htm")
    with pytest.raises(FilingIndexError, match="0000950170-24-087843"):
        text_documents(docs, primary_type="10-K", accession="0000950170-24-087843")
    with pytest.raises(FilingIndexError, match="0000950170-24-087843"):
        sgml_documents("<SEC-DOCUMENT>nothing</SEC-DOCUMENT>", accession="0000950170-24-087843")


def test_old_index_is_not_an_error():
    assert text_documents(_index("index_1999.htm"), primary_type="10-K") == []
