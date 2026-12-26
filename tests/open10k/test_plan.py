from __future__ import annotations

from datetime import date

import pytest

from company_corpus.models import FilingRecord
from company_corpus.open10k.plan import Members, load_members, make_plan, members_of
from company_corpus.storage import Storage

from .conftest import GONE, KEPT, OTHER, doc


def acc(n, year=5, cik="0000000101"):
    return f"{cik}-{year:02d}-{n:06d}"


@pytest.fixture
def plan(world):
    def go(data, members=None, prior=(), **kw):
        w = world(data)
        w.index()
        storage = Storage(w.config)
        storage.save_records(prior, dry_run=False)
        return make_plan(w.config, storage, members or members_of([GONE, KEPT]),
                         data_files=w.hub.files(), **kw)
    return go


def test_forms_amendments_and_companies(plan):
    rows = [doc(acc(n), GONE, form=f) for n, f in enumerate(
        ["10-K", "10-K405", "10-K/A", "10KSB", "10-KT", "20-F", "40-F", "20-F/A"], 1)]
    rows.append(doc(acc(20), OTHER))
    p = plan([rows])
    assert [f.form for f in p.filings] == ["10-K", "10-K405", "10-K/A", "10KSB", "10-KT"]


def test_one_filing_of_two_companies_gives_two(plan):
    p = plan([[doc(acc(1), [OTHER, KEPT, GONE])]])
    assert sorted(f.cik for f in p.filings) == [GONE, KEPT]
    assert len({f.doc_id for f in p.filings}) == 2 and p.filings[0].ciks == (OTHER, KEPT, GONE)


def test_a_filing_without_company_is_counted(plan):
    assert plan([[doc(acc(1), []), doc(acc(2), GONE)]]).counts["without_cik"] == 1


@pytest.mark.parametrize("form, types, wanted", [
    ("10-K", ["10-K", "EX-13", "EX-21", "EX-13.1", "EX-130"], [1, 2, 4]),
    ("10-K", ["EX-13", "10-K", "10-K"], [2, 3, 1]),
    ("10-K405", ["10-K", "EX-27"], [1]),
    ("10-K", ["EX-27", "10-K405", "10-Q"], [2])])
def test_documents_kept(plan, form, types, wanted):
    p = plan([[doc(acc(1), GONE, form=form, seq=n, type_=t, text=f"text {n}")
               for n, t in enumerate(types, 1)]])
    f, = p.filings
    assert [d.sequence for d in f.wanted] == wanted and len(f.documents) == len(types)


def test_refusals_seen_from_the_index(plan):
    p = plan([[doc(acc(1), GONE, seq=2, type_="EX-13"), doc(acc(2), GONE)],
              [doc(acc(2), GONE, seq=2, type_="EX-13")]])
    assert [(f.accession, r) for f, r in sorted(p.refused, key=lambda x: x[1])] == [
        (acc(1), "no_primary"), (acc(2), "split_across_files")]
    assert p.filings == []


def row(**kw):
    return FilingRecord(**{**dict(cik=GONE, form_type="A1", sec_form="10-K", accession=acc(1),
                                  company="Ours Inc", filing_date=date(2005, 3, 1)), **kw})


def test_our_text_is_never_replaced(plan):
    ours = row(markdown_path="x.md", markdown_sha256="0" * 64)
    for kw in ({}, {"overwrite": True}, {"fill_existing": True}):
        p = plan([[doc(acc(1), GONE)]], prior=[ours], **kw)
        assert p.filings == [] and p.counts["held"] == 1


def test_a_row_without_text_is_filled_only_when_asked(plan):
    p = plan([[doc(acc(1), GONE)]], prior=[row()])
    assert p.filings == [] and p.counts["held_without_text"] == 1
    p = plan([[doc(acc(1), GONE)]], prior=[row()], fill_existing=True)
    assert p.filings[0].prior.company == "Ours Inc"


def test_another_date_is_reported(plan):
    p = plan([[doc(acc(1), GONE)]], prior=[row(filing_date=date(2005, 3, 2))])
    assert p.date_conflicts == [{"cik": GONE, "accession": acc(1), "dataset": "2005-03-01",
                                 "ours": "2005-03-02"}]


def test_holes(plan):
    def filing(n, y, form="10-K"):
        return doc(acc(n, y % 100), GONE, day=date(y, 3, 1), form=form)
    files = [[filing(1, 2004), filing(2, 2005, "10-K/A"), filing(3, 2007)]]
    assert plan(files, members_of([GONE])).holes == [(GONE, 2005), (GONE, 2006)]
    dated = Members([GONE, KEPT], years={GONE: {2006, 2007, 2008}, KEPT: {2007}})
    p = plan(files, dated)
    assert p.holes == [(GONE, 2006), (GONE, 2008), (KEPT, 2007)] and p.companies_absent == [KEPT]
    assert plan(files, dated, years=(2008, 2009)).holes == [(GONE, 2008)]


def test_years_and_files(plan):
    files = [[doc(acc(1), GONE)], [doc(acc(2, 6), GONE, day=date(2006, 3, 1))]]
    assert [f.accession for f in plan(files, years=(2006, 2006)).filings] == [acc(2, 6)]
    assert [f.accession for f in plan(files, files=[0]).filings] == [acc(1)]


def test_a_filing_is_read_whole_even_for_one_file(plan):
    files = [[doc(acc(1), GONE)], [doc(acc(1), GONE, seq=2, type_="GRAPHIC", text="x"),
                                   doc(acc(1), GONE, seq=3, type_="EX-13")]]
    for n in (0, 1):
        p = plan(files, files=[n])
        assert p.filings == [] and [r for _, r in p.refused] == ["split_across_files"]


def test_a_document_in_another_file_is_listed(plan):
    files = [[doc(acc(1), GONE)], [doc(acc(1), GONE, seq=2, type_="GRAPHIC", text="x")]]
    assert plan(files, files=[1]).filings == []  # its main document is in the other file
    p = plan(files, files=[0])
    assert [d.sequence for d in p.filings[0].documents] == [1, 2]


def test_members_file(tmp_path):
    path = tmp_path / "m.csv"
    path.write_text("quarter,cik,name\n2010-06-30,101,New Co\n2007-03-31,101,Old Co\n,202,\n"
                    "2007-03-31,,Lost Co\n2007-06-30,,Lost Co\n")
    m = load_members(path)
    assert m.unnumbered == ["Lost Co"]
    assert m.ciks == [GONE, KEPT] and m.years == {GONE: {2007, 2010}, KEPT: set()}
    assert m.name_as_of(GONE, date(2007, 3, 30), max_age_days=100) is None  # not known yet
    assert m.name_as_of(GONE, date(2007, 7, 9), max_age_days=100) == "Old Co"
    assert m.name_as_of(GONE, date(2007, 7, 10), max_age_days=100) is None  # left the list
    assert m.latest_name(GONE) == "New Co" and m.latest_name(KEPT) is None
    path.write_text("cik\nABC\n")
    with pytest.raises(ValueError, match="line 2"):
        load_members(path)
    path.write_text("ticker\nABC\n")
    with pytest.raises(ValueError, match="cik"):
        load_members(path)
