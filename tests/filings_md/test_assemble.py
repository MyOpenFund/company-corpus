import hashlib
from datetime import date

import pytest

from company_corpus import __version__
from company_corpus.filings_md import SourceDoc
from company_corpus.filings_md.assemble import assemble_filing, filing_title
from company_corpus.filings_md.convert import Converted

PRIMARY = ("Cover page text here.\n\nItem 1. Business\n\nWe sell things.\n\n"
           "Item 1A. Risk Factors\n\nRisky.\n\nItem 7. Management's Discussion\n\nSee Exhibit 13.\n\n"
           "Item 8. Financial Statements\n\nIncorporated by reference.\n")


def _doc(name, typ, desc, md, raw=None, ratio=1.0):
    raw = raw if raw is not None else f"<html>{md}</html>".encode()
    sd = SourceDoc(name=name, type=typ, description=desc, url=f"https://x/{name}", sequence=1)
    return sd, Converted(markdown=md, source_words=10, markdown_words=10, ratio=ratio), raw


def _docs():
    return [
        _doc("a.htm", "10-K", "Annual report", PRIMARY),
        _doc("ex13.htm", "EX-13", "Annual report to shareholders", "Management's Discussion of results."),
        _doc("ex21.htm", "EX-21", "", "Subsidiaries: Foo Ltd."),
    ]


def _run(docs=None, form="10-K"):
    return assemble_filing(docs or _docs(), form=form, title="T", min_word_ratio=0.98)


def test_sections_tile_the_markdown():
    md, side = _run()
    spans = sorted(side["sections"], key=lambda s: s["start"])
    assert spans[0]["start"] == 0 and spans[-1]["end"] == len(md)
    for a, b in zip(spans, spans[1:]):
        assert a["end"] == b["start"]
    assert all(s["start"] < s["end"] for s in spans)


def test_items_named_and_exhibits_named_by_type():
    _, side = _run()
    by = {s["name"]: s for s in side["sections"]}
    assert {"Item 1", "Item 1A", "Item 7", "EX-13", "EX-21"} <= set(by)
    assert by["Item 7"]["kind"] == "item" and by["EX-13"]["kind"] == "exhibit"
    assert by["Item 7"]["source"] == "a.htm" and by["EX-13"]["source"] == "ex13.htm"
    assert side["sections"][0]["kind"] == "other" and side["sections"][0]["name"] == "Other"


def test_two_exhibits_same_base_type_distinct():
    docs = _docs()[:1] + [_doc("e1.htm", "EX-10.1", "Plan", "one"), _doc("e2.htm", "EX-10.2", "Lease", "two"),
                          _doc("e3.htm", "EX-21", "", "x")]
    md, side = _run(docs)
    names = [s["name"] for s in side["sections"] if s["kind"] == "exhibit"]
    assert names == ["EX-10.1", "EX-10.2", "EX-21"]
    assert "# EX-21\n\n" in md and "# EX-10.1 — Plan\n\n" in md


def test_duplicate_exhibit_type_suffixed():
    docs = _docs()[:1] + [_doc("a.htm2", "EX-10", "A", "one"), _doc("b.htm", "EX-10", "B", "two"),
                          _doc("c.htm", "EX-10", "C", "three")]
    _, side = _run(docs)
    assert [s["name"] for s in side["sections"] if s["kind"] == "exhibit"] == ["EX-10", "EX-10#2", "EX-10#3"]


def test_mdna_in_exhibit_13():
    md, side = _run()
    s = next(s for s in side["sections"] if s["name"] == "EX-13")
    assert "Management's Discussion" in md[s["start"]:s["end"]]
    assert md[s["start"]:s["end"]].lstrip().startswith("# EX-13 — Annual report to shareholders")


def test_no_item_primary_is_one_other_section():
    md, side = _run([_doc("a.htm", "10-K", "", "Just prose, no items."), _doc("e.htm", "EX-21", "", "x")])
    assert [(s["name"], s["kind"]) for s in side["sections"]] == [("Other", "other"), ("EX-21", "exhibit")]
    assert side["sections"][0]["start"] == 0


def test_offsets_are_code_points():
    md, side = _run([_doc("a.htm", "10-K", "", "Ünï — «x»\n\n" + PRIMARY), _doc("e.htm", "EX-21", "é", "y")])
    s = next(s for s in side["sections"] if s["name"] == "EX-21")
    assert md[s["start"]:s["end"]].lstrip().startswith("# EX-21 — é")


def test_sources_carry_sha256_of_original_bytes():
    docs = _docs()
    _, side = _run(docs)
    for (sd, _c, raw), src in zip(docs, side["sources"]):
        assert src["sha256"] == hashlib.sha256(raw).hexdigest()
        assert src["bytes"] == len(raw)
        assert (src["name"], src["type"], src["description"], src["url"]) == (
            sd.name, sd.type, sd.description, sd.url)


def test_sidecar_header_and_conversion():
    docs = [_doc("a.htm", "10-K", "", PRIMARY, ratio=0.99)]
    _, side = assemble_filing(docs, form="10-K", title="My title", min_word_ratio=0.9)
    assert side["schema"] == 1 and side["title"] == "My title" and side["form"] == "10-K"
    assert side["conversion"] == {"package_version": __version__, "min_word_ratio": 0.9,
                                  "ratios": {"a.htm": 0.99}}
    assert "accepted_at" not in side


def test_deterministic():
    assert _run() == _run()


def test_filing_title():
    assert filing_title("Acme Corp", "10-K", "2024-12-31", "2025-02-14") == (
        "Acme Corp 10-K for the period ended 2024-12-31, filed 2025-02-14")
    assert filing_title("Acme", "10-K", date(2024, 12, 31), date(2025, 2, 14)) == (
        "Acme 10-K for the period ended 2024-12-31, filed 2025-02-14")


def test_filing_title_without_a_period():
    assert filing_title("Acme", "10-K405", None, "1999-12-08") == "Acme 10-K405, filed 1999-12-08"
    assert filing_title("Acme", "10-K", "", date(1999, 12, 8)) == "Acme 10-K, filed 1999-12-08"


def test_min_word_ratio_is_required():
    with pytest.raises(TypeError):
        assemble_filing(_docs(), form="10-K", title="T")
