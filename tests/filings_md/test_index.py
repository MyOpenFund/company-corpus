from pathlib import Path

import pytest

from company_corpus.filings_md import (
    FilingIndexError, SourceDoc, needs_complete_submission, parse_index_page, sgml_documents,
    text_documents)

FIX = Path(__file__).parent.parent / "fixtures" / "filings_md"
BASE = "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123"


def _index(name):
    return parse_index_page((FIX / name).read_text(), base_url=BASE)


def test_parse_keeps_every_row_of_both_tables():
    docs = _index("index_2024.htm")
    names = [d.name for d in docs]
    assert len(docs) == 24
    # "Document Format Files" table
    assert "aapl-20240928_g1.jpg" in names and "0000320193-24-000123.txt" in names
    # "Data Files" table, same header
    assert {"aapl-20240928.xsd", "aapl-20240928_lab.xml", "aapl-20240928_htm.xml"} <= set(names)
    xsd = next(d for d in docs if d.name.endswith(".xsd"))
    assert (xsd.type, xsd.sequence) == ("EX-101.SCH", 14)
    primary = docs[0]
    assert (primary.name, primary.type, primary.sequence) == ("aapl-20240928.htm", "10-K", 1)
    assert primary.url == f"{BASE}/aapl-20240928.htm"  # not the /ix?doc= viewer link
    complete = next(d for d in docs if d.name.endswith(".txt"))
    assert (complete.type, complete.sequence) == ("", 0)


def test_selects_primary_then_text_exhibits_in_order():
    docs = text_documents(_index("index_2024.htm"), primary_type="10-K")
    assert [d.type for d in docs] == [
        "10-K", "EX-4.1", "EX-10.19", "EX-10.20", "EX-10.21", "EX-10.22", "EX-19.1", "EX-21.1",
        "EX-23.1", "EX-31.1", "EX-31.2", "EX-32.1", "EX-97.1"]
    assert all(d.url.startswith(BASE + "/") for d in docs)
    assert [d.sequence for d in docs] == list(range(1, 14))


def test_text_documents_excludes_data_files_graphics_and_complete_submission():
    names = {d.name for d in text_documents(_index("index_2024.htm"), primary_type="10-K")}
    assert not any(n.endswith((".xsd", ".xml", ".jpg", ".txt")) for n in names)


def test_primary_is_first_even_when_listed_later():
    docs = [SourceDoc("ex.htm", "EX-13", "", "u/ex.htm", 1),
            SourceDoc("b.htm", "10-K", "", "u/b.htm", 5),
            SourceDoc("a.htm", "10-K", "", "u/a.htm", 3)]
    assert [d.name for d in text_documents(docs, primary_type="10-K")] == ["a.htm", "ex.htm", "b.htm"]


def test_old_index_needs_complete_submission():
    docs = _index("index_1999.htm")
    assert len(docs) == 9
    assert [d.type for d in docs][:3] == ["10-K", "EX-3.3", "EX-10.A-6"]
    assert all(d.name == "" and d.url == "" for d in docs[:-1])  # empty links, no names
    assert needs_complete_submission(docs) is True
    assert needs_complete_submission(_index("index_2024.htm")) is False
    # the complete submission row exists but is never a text document
    assert docs[-1].name.endswith(".txt")
    assert all(d.name != docs[-1].name for d in text_documents(docs, primary_type="10-K"))


def test_excludes_r_pages_xbrl_images_index():
    names = {d.name for d in text_documents(_index("index_2024.htm"), primary_type="10-K")}
    assert not names & {"R1.htm", "FilingSummary.xml", "aapl-20240928.xsd"}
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
    assert out[2][1] == b"<ARTICLE> 5"
    assert [d.type for d in text_documents([d for d, _ in out], primary_type="10-K")] == [
        "10-K", "EX-13", "EX-27"]


def test_no_text_document_raises():
    docs = _index("index_xml_only.htm")
    with pytest.raises(FilingIndexError, match="0000320193-24-000123"):
        text_documents(docs, primary_type="10-K", accession="0000320193-24-000123")
    with pytest.raises(FilingIndexError, match="0000320193-24-000123"):
        sgml_documents("<SEC-DOCUMENT>nothing</SEC-DOCUMENT>", accession="0000320193-24-000123")


def test_old_index_is_not_an_error():
    assert text_documents(_index("index_1999.htm"), primary_type="10-K") == []


def test_size_column_read_but_not_part_of_equality():
    docs = _index("index_2024.htm")
    by_name = {d.name: d for d in docs}
    assert by_name["aapl-20240928.htm"].size == 1503780
    assert by_name["0000320193-24-000123.txt"].size == 9759333
    assert by_name["aapl-20240928.htm"] == SourceDoc(
        name="aapl-20240928.htm", type="10-K", description="10-K",
        url=f"{BASE}/aapl-20240928.htm", sequence=1)
    assert _index("index_1999.htm")[0].size == 319684  # nameless old rows keep their size


ATT_BASE = "https://www.sec.gov/Archives/edgar/data/732717/000073271701000019"


def test_document_name_comes_from_the_href_not_the_link_text():
    # AT&T 10-K 0000732717-01-000019: the page shows "0001.htm", the file is
    # "0000732717-01-000019-0001.htm" (the link text gives a permanent 404).
    docs = parse_index_page((FIX / "index_att_2001.htm").read_text(), base_url=ATT_BASE)
    primary = docs[0]
    assert (primary.name, primary.type, primary.sequence) == (
        "0000732717-01-000019-0001.htm", "10-K", 1)
    assert primary.url == f"{ATT_BASE}/0000732717-01-000019-0001.htm"
    assert docs[1].name == "exh3a.htm"
    assert text_documents(docs, primary_type="10-K")[0].name == "0000732717-01-000019-0001.htm"


def test_href_outside_the_filing_folder_falls_back_to_the_link_text():
    html = ('<table class="tableFile"><tr><th>Seq</th><th>Description</th><th>Document</th>'
            '<th>Type</th><th>Size</th></tr><tr><td>1</td><td>10-K</td>'
            '<td><a href="/Archives/edgar/data/1/0000000001-01-000001/other.htm">a.htm</a></td>'
            '<td>10-K</td><td>10</td></tr><tr><td>2</td><td>EX-1</td>'
            '<td><a href="/ix?doc=/Archives/edgar/data/320193/000032019324000123/b.htm">b.htm</a>'
            '</td><td>EX-1</td><td>10</td></tr></table>')
    docs = parse_index_page(html, base_url=BASE)
    assert [d.name for d in docs] == ["a.htm", "b.htm"]


def test_sgml_parts_are_the_original_bytes_in_the_decoding_charset():
    raw = (FIX / "sgml_1999.txt").read_bytes().replace(
        b"Plain text exhibit.", "Plain caf\xe9 cr\xe8me exhibit.".encode("latin-1"))
    text = raw.decode("iso-8859-1")
    out = sgml_documents(text, encoding="ISO-8859-1")
    assert out[1][1] == "Plain caf\xe9 cr\xe8me exhibit.\nSecond line.".encode("latin-1")
    assert out[1][1] in raw  # the part's own bytes
    assert sgml_documents(text)[1][1] == out[1][1].decode("latin-1").encode("utf-8")  # default


def _response(content: bytes, ctype: str):
    import requests

    resp = requests.Response()
    resp.status_code, resp._content = 200, content
    resp.headers["Content-Type"] = ctype
    resp.encoding = requests.utils.get_encoding_from_headers(resp.headers)
    return resp


def test_decode_response_falls_back_to_utf8_for_an_unknown_declared_charset():
    from company_corpus.filings_md.index import decode_response, part_bytes

    raw = "Plain café text.".encode()
    text, encoding = decode_response(_response(raw, "text/plain; charset=x-bogus-charset"))
    assert encoding == "utf-8" and text == "Plain café text."
    assert part_bytes(text, encoding) == raw  # no LookupError downstream
    _, known = decode_response(_response(b"x", "text/plain; charset=windows-1252"))
    assert known == "windows-1252"  # a known declared charset is kept as declared
