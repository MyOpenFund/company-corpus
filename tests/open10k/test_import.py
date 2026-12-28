from __future__ import annotations

import hashlib
import json
import unicodedata
from datetime import date

import pytest
from vault_contract import check_row, load_vocabulary

from company_corpus.config import Config
from company_corpus.filings_md.pipeline import markdown_universe
from company_corpus.models import FilingRecord
from company_corpus.open10k import pipeline
from company_corpus.open10k.build import NORMALIZATION
from company_corpus.open10k.index import IndexMismatch, index_file
from company_corpus.open10k.pipeline import import_filings
from company_corpus.open10k.plan import load_members, make_plan, members_of
from company_corpus.open10k.sec_archive import SecArchive
from company_corpus.pipeline import download_universe
from company_corpus.storage import Storage
from company_corpus.verify import verify
from company_corpus.vocabulary import build_vocabulary

from .conftest import GONE, KEPT, doc, ids_of, ten_k
from .test_dates_and_origin import archive

A1, A2, A3 = (f"0000000101-0{n}-000001" for n in (5, 6, 7))


def two_files():
    return [[doc(A1, GONE, filename="a10k.htm"),
             doc(A1, GONE, seq=2, type_="EX-13", text="ANNUAL REPORT\nThe year was good."),
             doc(A1, GONE, seq=3, type_="EX-21", text="Sub Ltd")],
            [doc(A2, GONE, day=date(2006, 3, 1)), doc(A3, [KEPT, GONE], form="10-K/A",
                                                      day=date(2007, 5, 1))]]


def run(w, members=None, *, reindex=True, archive_dir=None, limit=None, keep_files=False, **kw):
    if reindex:
        w.index()
    members = members or members_of([GONE, KEPT])
    storage = Storage(w.config)
    plan = make_plan(w.config, storage, members, data_files=w.hub.files(), **kw)
    sec = SecArchive(Config(data_dir=archive_dir) if archive_dir else w.config)
    rep = import_filings(plan, config=w.config, hub=w.hub, storage=storage, members=members,
                         archive=sec, limit=limit, keep_files=keep_files)
    assert rep.planned == rep.written + rep.refused_total + rep.lost_with_file + rep.left
    return rep


def rows(w, cik=GONE):
    return {r.accession: r for r in Storage(w.config).load_manifest(cik).values()}


def files_of(w, rec):
    md = (w.config.data_dir / rec.markdown_path).read_bytes().decode()
    return md, json.loads((w.config.data_dir / rec.sections_path).read_text())


def snapshot(w):
    return {str(p.relative_to(w.config.data_dir)): p.read_bytes()
            for d in ("raw", "manifest") for p in sorted((w.config.data_dir / d).rglob("*")) if p.is_file()}


def test_the_corpus_it_writes_is_sound(world):
    w = world(two_files())
    rep = run(w)
    assert (rep.written, rep.refused_total, rep.files_read) == (4, 0, 2)
    assert verify(w.config, check_hashes=True) == []
    vocabulary = load_vocabulary(build_vocabulary(w.config))
    for cik in (GONE, KEPT):
        for line in w.config.manifest_file(cik).read_text().splitlines():
            row = json.loads(line)
            checked = check_row(row, vocabulary, expected_corpus="company")
            assert checked.accepted, checked
            assert row["markdown_source"] == "kl3m-data-edgar-10-k@db0a4540aaf4"
            assert row["accepted_at"] is None and row["mime_type"] == "text/markdown"
    assert not list(w.hub.local(w.hub.files()[0]).parent.glob("*"))  # data files deleted


def test_text_sections_and_sidecar(world):
    w = world(two_files())
    run(w)
    rec = rows(w)[A1]
    md, side = files_of(w, rec)
    assert md == ten_k(2005) + "\n\n# EX-13\n\nANNUAL REPORT\nThe year was good."
    assert [s["name"] for s in side["sections"]] == [
        "Other", "Item 1", "Item 1A", "Item 7", "Item 8", "EX-13"]
    assert "".join(md[s["start"]:s["end"]] for s in side["sections"]) == md
    assert side["schema"] == 1 and side["accepted_at"] is None and side["ciks"] == [GONE]
    for s in side["sources"] + rec.sources:
        assert s["sha256"] is None and s["text_sha256"] and s["dataset"]
    assert "ratios" not in side["conversion"] and side["conversion"]["license"] == "CC BY 4.0"
    assert side["conversion"]["text_exact"] is True
    assert [(s["seq"], s["kept"], s["reason"]) for s in rec.sources] == [
        (1, "markdown", None), (2, "markdown", None), (3, "skipped", None)]
    assert rec.primary_doc_url.endswith("/101/000000010105000001/a10k.htm")
    assert rec.submission_url.endswith(f"/101/000000010105000001/{A1}.txt")


def test_two_companies_two_rows_two_files(world):
    w = world(two_files())
    run(w)
    a, b = rows(w)[A3], rows(w, KEPT)[A3]
    assert a.markdown_path != b.markdown_path and a.sec_form == b.sec_form == "10-K/A"
    assert a.markdown_sha256 == b.markdown_sha256


@pytest.mark.parametrize("form, items", [("10-K405", True), ("10KT405/A", True), ("10-KT", True),
                                         ("10KSB", False), ("10-KSB/A", False)])
def test_items_follow_the_form(world, form, items):
    w = world([[doc(A1, GONE, form=form)]])
    rep = run(w)
    _, side = files_of(w, rows(w)[A1])
    assert any(s["kind"] == "item" for s in side["sections"]) is items
    assert side["form"] == form and rep.no_items == (not items)


def test_line_breaks_are_the_corpus_s(world):
    w = world([[doc(A1, GONE, text="one\r\ntwo\rthree\n")]])
    assert run(w).normalised == 0  # the hash is taken before the line breaks change
    assert files_of(w, rows(w)[A1])[0] == "one\ntwo\nthree\n"


def test_a_normalised_text_is_flagged(world):
    original = ten_k(2005) + "Notes at 5½ %, 3 m²."
    ids = ids_of(unicodedata.normalize("NFKC", original))
    w = world([[doc(A1, GONE, text=original, ids=ids)]])
    rep = run(w)
    assert (rep.normalised, rep.restored) == (1, 0)
    rec = rows(w)[A1]
    conv = files_of(w, rec)[1]["conversion"]
    assert (conv["text_exact"], conv["normalization"], conv["fraction_slashes"]) == (False, NORMALIZATION, 1)
    assert (rec.sources[0]["text_exact"], rec.sources[0]["text_restored"]) == (False, False)
    assert rec.to_row()["text_exact"] is False


def normalised(original, acc=A1, **kw):
    return doc(acc, GONE, text=original, ids=ids_of(unicodedata.normalize("NFKC", original)), **kw)


def test_a_normalised_text_is_put_back_and_proven(world):
    body = ten_k(2005).replace("Item 1A. Risk Factors", "Item 1A. Risk Factors…")
    original = body + "¨ Yes\r\nThe 5½% Notes of Acme™, a non\u2011bank.\r\n"
    w = world([[normalised(original)]])
    rep = run(w)
    assert (rep.restored, rep.normalised) == (1, 0)
    rec = rows(w)[A1]
    md, side = files_of(w, rec)
    assert md == original.replace("\r\n", "\n")
    assert "".join(md[s["start"]:s["end"]] for s in side["sections"]) == md
    assert "Item 1A" in [s["name"] for s in side["sections"]]
    conv = side["conversion"]
    assert (conv["text_exact"], conv["text_restored"], conv["normalization"]) == (True, True, None)
    assert (rec.sources[0]["text_exact"], rec.sources[0]["text_restored"]) == (True, True)
    assert rec.to_row()["text_exact"] is True
    assert verify(w.config, check_hashes=True) == []


def test_the_search_can_be_turned_off_and_on_again(world):
    w = world([[normalised(ten_k(2005) + "5½%")]])
    w.config.open_10k_restore_max_tries = 0
    assert (run(w).normalised, rows(w)[A1].text_exact) == (1, False)
    assert rows(w)[A1].sources[0]["text_restored"] is None
    assert run(w).planned == 0  # still off: nothing new to learn
    w.config.open_10k_restore_max_tries = 40
    assert (run(w).restored, rows(w)[A1].text_exact) == (1, True)
    assert run(w).planned == 0


def test_the_rows_of_a_version_that_did_not_search_are_read_again_once(world):
    w = world([[normalised(ten_k(2005) + "5½%"), normalised(ten_k(2005) + "3 m²", acc=A2),
                doc(A3, GONE)]])
    w.config.open_10k_restore_max_tries = 0
    run(w)
    path = w.config.manifest_file(GONE)
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    for row in lines:  # as the former version wrote them
        del row["text_exact"], row["attribution"]
        for s in row["sources"]:
            del s["text_restored"]
    path.write_text("".join(json.dumps(row) + "\n" for row in lines))
    w.config.open_10k_restore_max_tries = 40
    rep = run(w)
    assert (rep.written, rep.restored, rep.normalised) == (3, 1, 1)
    written = {r["accession"]: r for r in map(json.loads, path.read_text().splitlines())}
    assert {k: r["text_exact"] for k, r in written.items()} == {A1: True, A2: False, A3: True}
    assert all(r["attribution"] for r in written.values())
    assert run(w).planned == 0


@pytest.mark.parametrize("bad, reason", [
    (dict(ids=[65, 299]), "unknown_token"), (dict(ids=[0xE2, 0x82]), "not_utf8"),
    (dict(n_tokens=5), "length_mismatch"), (dict(sha="0" * 64, text="5½"), "hash_mismatch"),
    (dict(text=" \n "), "empty")])
def test_a_bad_document_refuses_its_filing_only(world, bad, reason):
    w = world([[doc(A1, GONE), doc(A1, GONE, seq=2, type_="EX-13", **bad),
                doc(A2, GONE, day=date(2006, 3, 1))]])
    rep = run(w)
    assert rep.refused == {reason: 1} and list(rows(w)) == [A2]
    trail = [json.loads(x) for x in w.config.discovery_errors_path.read_text().splitlines()]
    assert [(t["source"], t["reason"], t["accession"]) for t in trail] == [("open_10k", reason, A1)]
    assert verify(w.config, check_hashes=True) == []


def test_rows_without_a_company_name_are_counted(world, tmp_path):
    path = tmp_path / "m.csv"
    path.write_text("cik,name,quarter\n101,Vanished Co,2006-01-31\n202,,2007-04-30\n")
    w = world(two_files())
    rep = run(w, load_members(path))
    named = {(cik, r.accession): r.company for cik in (GONE, KEPT) for r in rows(w, cik).values()}
    assert named == {(GONE, A1): "", (GONE, A2): "Vanished Co", (GONE, A3): "", (KEPT, A3): ""}
    assert (rep.written, rep.without_name) == (4, 3)


def test_a_second_run_downloads_nothing(world):
    w = world(two_files())
    run(w)
    before, w.session.calls = snapshot(w), []
    rep = run(w)
    assert rep.planned == 0 and w.session.calls == [] and snapshot(w) == before


def test_a_damaged_text_is_done_again_and_only_its_file_is_read(world):
    w = world(two_files())
    run(w)
    before, w.session.calls = snapshot(w), []
    (w.config.data_dir / rows(w)[A2].markdown_path).write_text("cut")
    assert run(w).written == 1
    assert len(w.downloads()) == 1 and snapshot(w) == before


def test_other_documents_wanted_means_done_again(world):
    w = world(two_files())
    run(w)
    w.config.open_10k_exhibit_types = ("EX-13", "EX-21")
    assert run(w).written == 1
    assert "Sub Ltd" in files_of(w, rows(w)[A1])[0]


def test_a_crash_before_the_rows_are_saved(world, monkeypatch):
    w = world(two_files())
    real = Storage.save_records

    def crash(self, records, **kw):
        if any(r.accession == A2 for r in records):
            raise KeyboardInterrupt
        return real(self, records, **kw)

    monkeypatch.setattr(Storage, "save_records", crash)
    with pytest.raises(KeyboardInterrupt):
        run(w)
    assert list(rows(w)) == [A1] and not list(w.config.open_10k_dir.glob("files/*"))
    monkeypatch.undo()
    w.session.calls = []
    assert run(w).written == 3 and len(w.downloads()) == 1
    assert verify(w.config, check_hashes=True) == []


def test_a_crash_while_texts_are_replaced_leaves_sound_rows(world, monkeypatch):
    w = world(two_files())
    run(w)
    real, seen = pipeline._write, []

    def full_disk(planned, *a, **kw):
        seen.append(planned)
        if len(seen) == 3:
            raise OSError(28, "No space left on device")
        return real(planned, *a, **kw)

    monkeypatch.setattr(pipeline, "_write", full_disk)
    w.config.open_10k_exhibit_types = ()  # so that the new texts differ
    with pytest.raises(OSError):
        run(w, overwrite=True)
    assert verify(w.config, check_hashes=True) == []
    assert "ANNUAL REPORT" not in files_of(w, rows(w)[A1])[0]


def test_an_hour_already_known_stays_in_both_places(world, tmp_path):
    w = world([[doc(A1, GONE)]])
    archive(tmp_path / "main", stamps={A1: "2005-03-01T21:05:00.000Z"})
    run(w, archive_dir=tmp_path / "main")
    run(w, overwrite=True)
    rec = rows(w)[A1]
    assert rec.accepted_at == files_of(w, rec)[1]["accepted_at"] == "2005-03-01T16:05:00-05:00"


def test_an_index_of_another_file_stops_the_run(world):
    w = world(two_files())
    w.index()
    index_file(w.config, 0).write_bytes(index_file(w.config, 1).read_bytes())
    with pytest.raises(IndexMismatch):
        run(w)
    assert rows(w) == {}


@pytest.mark.parametrize("other", [
    doc(A2, GONE), doc(A1, GONE, seq=2, type_="10-K"), doc(A1, GONE, text="other"),
    doc(A1, GONE, day=date(2005, 3, 2), text=ten_k(2005)), doc(A1, KEPT), doc(A1, [GONE, KEPT]),
    doc(A1, GONE, form="10-K/A", type_="10-K"), doc(A1, GONE, filename="x.htm")])
def test_every_key_of_the_index_is_checked(world, other):
    w = world([[doc(A1, GONE)]])
    w.index()
    w.set_files([[other]])
    (w.config.open_10k_dir / "files.json").unlink()
    with pytest.raises(IndexMismatch):
        run(w, reindex=False)


def test_a_file_that_cannot_be_read(world):
    w = world([[doc(f"0000000101-05-00000{n}", GONE)] for n in range(1, 6)])
    w.index()
    w.config.max_retries = 0
    names = [f.name for f in w.hub.files()]
    del w.session.routes[w.hub.url(names[0])]
    rep = run(w)
    assert (rep.written, rep.lost_with_file, rep.aborted) == (4, 1, None)
    for n in names:
        w.session.routes.pop(w.hub.url(n), None)
    rep = run(w, overwrite=True)
    assert rep.written == 0 and rep.lost_with_file == 3 and rep.left == 2 and rep.aborted


def test_a_copy_already_there_is_used_and_kept(world):
    w = world([[doc(A1, GONE)]])
    f = w.hub.files()[0]
    local = w.hub.local(f)
    local.parent.mkdir(parents=True)
    local.write_bytes(w.served[0].read_bytes())
    run(w)
    assert w.downloads() == [] and local.is_file()
    local.write_bytes(b"other")
    assert run(w, overwrite=True).written == 1 and len(w.downloads()) == 1


def test_limit(world):
    w = world(two_files())
    rep = run(w, limit=1)
    assert (rep.written, rep.left) == (1, 3) and len(w.downloads()) == 1
    assert run(w).written == 3


def test_name_and_hour_come_from_the_day(world, tmp_path):
    csv = tmp_path / "m.csv"
    csv.write_text("quarter,cik,name\n2006-02-10,101,Then Corp\n2020-01-31,101,Now Corp\n")
    w = world(two_files())
    run(w, load_members(csv))
    got = rows(w)
    assert (got[A1].company, got[A1].company_current) == ("", "Now Corp")
    assert files_of(w, got[A1])[1]["title"] == f"CIK {GONE} 10-K, filed 2005-03-01"
    assert "Now" not in got[A1].title and got[A2].company == "Then Corp"

    main = tmp_path / "main"
    archive(main, stamps={A1: "2005-03-01T21:05:00.000Z", A2: "2006-03-01T05:00:00.000Z"},
            name="Sec Name", former=[{"name": "Sec Then", "from": "2006-02-01T00:00:00Z",
                                      "to": "2010-01-01T00:00:00Z"}])
    rep = run(w, load_members(csv), archive_dir=main, overwrite=True)
    got = rows(w)
    assert rep.hours_known == 1 and got[A2].accepted_at is None
    assert got[A1].accepted_at == "2005-03-01T16:05:00-05:00" == files_of(w, got[A1])[1]["accepted_at"]
    assert (got[A1].company, got[A2].company) == ("", "Sec Then")
    assert got[A2].company_current == "Sec Name"


def test_filling_a_row_keeps_what_it_says(world):
    w = world([[doc(A1, GONE)]])
    ours = FilingRecord(cik=GONE, form_type="A1", sec_form="10-K", accession=A1, company="Ours Inc",
                        filing_date=date(2005, 3, 2), period_of_report=date(2004, 12, 31),
                        provenance="edgar_submissions", primary_doc_url="https://x/y.htm",
                        accepted_at="2005-03-02T09:00:00-05:00")
    Storage(w.config).save_records([ours], dry_run=False)
    assert run(w).planned == 0
    assert run(w, fill_existing=True).written == 1
    got = rows(w)[A1]
    assert (got.company, got.filing_date, got.period_of_report, got.provenance, got.primary_doc_url,
            got.accepted_at) == ("Ours Inc", date(2005, 3, 2), date(2004, 12, 31),
                                 "edgar_submissions", "https://x/y.htm", "2005-03-02T09:00:00-05:00")
    assert got.markdown_source.startswith("kl3m") and "Ours Inc" in files_of(w, got)[1]["title"]


def test_a_name_known_before_stays(world, tmp_path):
    csv = tmp_path / "m.csv"
    csv.write_text("quarter,cik,name\n2005-01-31,101,Then Corp\n")
    w = world([[doc(A1, GONE)]])
    run(w, load_members(csv))
    run(w, overwrite=True)
    got = rows(w)[A1]
    assert (got.company, got.company_current) == ("Then Corp", "Then Corp")
    assert files_of(w, got)[1]["title"].startswith("Then Corp 10-K")


def test_a_name_kept_is_of_the_same_day(world, tmp_path):
    csv = tmp_path / "m.csv"
    csv.write_text("quarter,cik,name\n2005-01-31,101,Then Corp\n")
    w = world([[doc(A1, GONE)]])
    run(w, load_members(csv))
    rec = rows(w)[A1]
    rec.filing_date = date(2009, 1, 1)
    Storage(w.config).save_records([rec], dry_run=False)
    run(w, overwrite=True)
    assert rows(w)[A1].company == ""


class NoNetwork:
    thread_safe = True

    def get(self, url, **_):
        raise AssertionError(f"request to {url}")


def test_filings_markdown_leaves_a_dataset_text(world):
    w = world(two_files())
    run(w)
    rep = markdown_universe([GONE], dry_run=True, config=w.config, fetcher=NoNetwork())
    assert (rep.skipped, rep.would_convert) == (3, 0)
    rep = markdown_universe([GONE], dry_run=True, config=w.config, fetcher=NoNetwork(),
                            only_skipped_exhibits=True)
    assert (rep.skipped, rep.would_convert) == (0, 0)


def test_the_sec_text_replaces_it_without_a_trace(tmp_path):
    from tests.filings_md.test_pipeline import ACC_2024, CIK, FakeFetcher, _routes
    config = Config(data_dir=tmp_path)
    storage = Storage(config)
    rec = FilingRecord(cik=CIK, form_type="A1", sec_form="10-K", accession=ACC_2024,
                       filing_date=date(2024, 11, 1), provenance="kl3m_edgar_10k",
                       markdown_path="gone.md", markdown_sha256="0" * 64, sections_path="gone.json",
                       sections_sha256="0" * 64,
                       sources=[{"seq": 1, "name": "x", "kept": "markdown", "dataset": "kl3m@1"}])
    storage.save_records([rec], dry_run=False)
    rep = markdown_universe([CIK], dry_run=False, config=config, fetcher=FakeFetcher(_routes()),
                            overwrite=True, workers=1)
    assert rep.converted == 1
    got, = storage.load_manifest(CIK).values()
    assert got.markdown_source == "sec"
    assert not {"markdown_source", "text_exact", "attribution"} & got.to_row().keys()


def test_a_later_discovery_keeps_the_origin(world):
    w = world([[doc(A1, GONE)]])
    run(w)
    found = FilingRecord(cik=GONE, form_type="A1", sec_form="10-K", accession=A1, company="Found",
                         filing_date=date(2005, 3, 1), provenance="edgar_submissions")
    Storage(w.config).save_records([found], dry_run=False)
    got = rows(w)[A1]
    assert got.company == "Found" and got.markdown_source.startswith("kl3m")
    assert run(w).planned == 0
    assert verify(w.config, check_hashes=True) == []


def test_download_asks_the_sec_for_the_original(world):
    w = world([[doc(A1, GONE)]])
    run(w)
    asked = []

    class Fetcher:
        def get_text(self, url, **_):
            asked.append(url)
            raise OSError("offline")

    assert download_universe([GONE], dry_run=False, config=w.config, fetcher=Fetcher()).errors == 1
    assert asked == [f"https://www.sec.gov/Archives/edgar/data/101/000000010105000001/{A1}.txt"]
    assert rows(w)[A1].markdown_source.startswith("kl3m")


def test_the_tokenizer_is_checked(world):
    w = world([[doc(A1, GONE)]])
    w.config.open_10k_tokenizer_sha256 = "0" * 64
    with pytest.raises(ValueError, match="tokenizer"):
        run(w)
    assert rows(w) == {}


def test_hashes_are_of_the_files(world):
    w = world([[doc(A1, GONE)]])
    run(w)
    rec = rows(w)[A1]
    data = (w.config.data_dir / rec.markdown_path).read_bytes()
    assert hashlib.sha256(data).hexdigest() == rec.markdown_sha256
    assert pipeline.SOURCE == "open_10k"
