from __future__ import annotations

from datetime import date

from company_corpus.config import normalize_cik
from company_corpus.models import FilingRecord
from company_corpus.ownership import (
    find_ownership_doc,
    form345_rows,
    form345_text,
    parse_13f,
    parse_form345,
    render_13f_html,
    render_form345_html,
    thirteenf_rows,
)
from company_corpus.pipeline import process_ownership
from company_corpus.storage import Storage
from company_corpus.taxonomy import FormType

FORM4_SUBMISSION = """<SEC-DOCUMENT>acc-f4.txt : 20240501
<SEC-HEADER></SEC-HEADER>
<DOCUMENT>
<TYPE>4
<SEQUENCE>1
<FILENAME>form4.xml
<TEXT>
<XML>
<?xml version="1.0"?>
<ownershipDocument>
  <documentType>4</documentType>
  <periodOfReport>2024-04-30</periodOfReport>
  <issuer><issuerCik>0000320193</issuerCik><issuerName>Apple Inc.</issuerName><issuerTradingSymbol>AAPL</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>0001214156</rptOwnerCik><rptOwnerName>COOK TIMOTHY D</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isOfficer>true</isOfficer><officerTitle>CEO</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2024-04-30</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>511000</value></transactionShares>
        <transactionPricePerShare><value>170.5</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>3280000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>
</XML>
</TEXT>
</DOCUMENT>
</SEC-DOCUMENT>
"""

THIRTEENF_SUBMISSION = """<SEC-DOCUMENT>acc-13f.txt : 20240501
<SEC-HEADER></SEC-HEADER>
<DOCUMENT>
<TYPE>13F-HR
<SEQUENCE>1
<FILENAME>primary_doc.xml
<TEXT>
<edgarSubmission><headerData/></edgarSubmission>
</TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>INFORMATION TABLE
<SEQUENCE>2
<FILENAME>infotable.xml
<TEXT>
<XML>
<?xml version="1.0" encoding="UTF-8"?>
<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
  <infoTable><nameOfIssuer>APPLE INC</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>037833100</cusip><value>1000000</value><shrsOrPrnAmt><sshPrnamt>5000</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
  <infoTable><nameOfIssuer>MICROSOFT CORP</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>594918104</cusip><value>2500000</value><shrsOrPrnAmt><sshPrnamt>6000</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
</informationTable>
</XML>
</TEXT>
</DOCUMENT>
</SEC-DOCUMENT>
"""

SC13D_SUBMISSION = """<SEC-DOCUMENT>acc-13d.txt : 20240501
<SEC-HEADER></SEC-HEADER>
<DOCUMENT>
<TYPE>SC 13D
<SEQUENCE>1
<FILENAME>sc13d.htm
<TEXT>
<html><body><p>The reporting person beneficially owns 6.5% of the common stock.</p></body></html>
</TEXT>
</DOCUMENT>
</SEC-DOCUMENT>
"""


# ---- Form 3/4/5 ----
def test_parse_form4_owner_role_and_transaction():
    xml = find_ownership_doc(FORM4_SUBMISSION, "E1")
    assert xml is not None
    f = parse_form345(xml)
    assert f.owner_name == "COOK TIMOTHY D"
    assert f.is_officer and f.officer_title == "CEO"
    assert "Officer (CEO)" in f.role
    assert f.issuer_symbol == "AAPL"
    assert len(f.transactions) == 1
    t = f.transactions[0]
    assert t.code == "S" and t.acquired_disposed == "D"
    assert t.shares == "511000" and t.price == "170.5" and t.shares_after == "3280000"


def test_form4_render_and_rows():
    f = parse_form345(find_ownership_doc(FORM4_SUBMISSION, "E1"))
    html = render_form345_html(f)
    assert "COOK TIMOTHY D" in html and "Common Stock" in html and "170.5" in html
    assert "disposed" in form345_text(f)
    rows = form345_rows("0000320193", "acc-f4", f)
    assert len(rows) == 1 and rows[0]["code"] == "S" and rows[0]["doc_type"] == "E1"


# ---- 13F ----
def test_parse_13f_holdings_and_aggregates():
    xml = find_ownership_doc(THIRTEENF_SUBMISSION, "E2")
    assert xml is not None
    holdings, agg = parse_13f(xml)
    assert len(holdings) == 2
    assert agg["num_positions"] == 2
    assert agg["total_value"] == 3500000
    assert agg["top"][0].issuer == "MICROSOFT CORP"  # largest by value
    rows = thirteenf_rows("0001067983", "acc-13f", holdings, value_unit="USD")
    assert len(rows) == 2 and rows[0]["doc_type"] == "E2"


def test_render_13f_html():
    holdings, agg = parse_13f(find_ownership_doc(THIRTEENF_SUBMISSION, "E2"))
    html = render_13f_html(holdings, agg, filer="Berkshire Hathaway", report="2024-03-31")
    assert "Berkshire Hathaway" in html and "MICROSOFT CORP" in html and "2,500,000" in html


def test_find_ownership_doc_missing():
    assert find_ownership_doc("no documents", "E1") is None


# ---- pipeline ----
def _seed(storage, **kw):
    rec = FilingRecord(filing_date=date(2024, 5, 1), **kw)
    storage.save_records([rec], dry_run=False)
    return rec


def test_process_ownership_parses_insider_and_13f(make_fetcher, config):
    st = Storage(config)
    _seed(st, cik="320193", form_type=FormType.E1, sec_form="4", accession="acc-f4",
          company="Apple Inc.", primary_doc_url="https://x/form4.xml",
          submission_url="https://sec/form4sub.txt")
    _seed(st, cik="320193", form_type=FormType.E2, sec_form="13F-HR", accession="acc-13f",
          company="Berkshire", submission_url="https://sec/13fsub.txt")

    fetcher = make_fetcher({"form4sub.txt": FORM4_SUBMISSION, "13fsub.txt": THIRTEENF_SUBMISSION})
    rep = process_ownership(["320193"], dry_run=False, config=config, fetcher=fetcher, storage=st)

    assert rep.parsed_insider == 1 and rep.parsed_13f == 1
    manifest = st.load_manifest("320193")
    e1 = next(r for r in manifest.values() if r.form_type is FormType.E1)
    assert e1.text_path and "COOK TIMOTHY D" in (config.data_dir / e1.text_path).read_text()
    # Normalized ownership rows written (1 insider txn + 2 holdings).
    rows = (config.ownership_dir / "0000320193.jsonl").read_text().splitlines()
    assert len(rows) == 3


def test_process_ownership_e3_passthrough(make_fetcher, config):
    st = Storage(config)
    _seed(st, cik="320193", form_type=FormType.E3, sec_form="SC 13D", accession="acc-13d",
          company="Apple Inc.", primary_doc_url="https://x/sc13d.htm",
          submission_url="https://sec/13dsub.txt")
    fetcher = make_fetcher({"13dsub.txt": SC13D_SUBMISSION})
    rep = process_ownership(["320193"], dry_run=False, config=config, fetcher=fetcher, storage=st)
    assert rep.passthrough == 1 and rep.parsed_insider == 0
    e3 = next(r for r in st.load_manifest("320193").values())
    # Narrative text kept from the generic extraction path.
    assert e3.text_path and "beneficially owns 6.5%" in (config.data_dir / e3.text_path).read_text()


def test_process_ownership_dry_run_writes_nothing(make_fetcher, config):
    st = Storage(config)
    _seed(st, cik="320193", form_type=FormType.E1, sec_form="4", accession="acc-f4",
          submission_url="https://sec/form4sub.txt")
    fetcher = make_fetcher({"form4sub.txt": FORM4_SUBMISSION})
    rep = process_ownership(["320193"], dry_run=True, config=config, fetcher=fetcher, storage=st)
    assert rep.parsed_insider == 0
    assert rep.would_download == 1, "a dry run counts what it WOULD download"
    assert not (config.data_dir / "raw").exists()
    assert not config.ownership_dir.exists()


def test_thirteenf_rows_carry_the_unit_they_are_given():
    from company_corpus.ownership import Holding, thirteenf_rows

    h = Holding(issuer="ACME CORP", title_of_class="COM", cusip="000000000",
                value=1000, shares=10, share_type="SH")
    for unit in ("USD_thousands", "USD", "unknown"):
        rows = thirteenf_rows("0001234567", "acc", [h], value_unit=unit)
        assert [(r["value"], r["value_unit"]) for r in rows] == [(1000, unit)]


# ---- --limit caps NEW DOWNLOADS, never repairs (mirror of download_universe) ----
def _e1(accession: str, day: int) -> FilingRecord:
    return FilingRecord(
        cik="320193", form_type=FormType.E1, sec_form="4", accession=accession,
        company="Apple Inc.", filing_date=date(2024, 5, day),
        primary_doc_url="https://x/form4.xml",
        submission_url="https://sec/form4sub.txt")


def _ownership_corpus(st: Storage, fetcher) -> None:
    """One never-downloaded filing (newest) in front of two half-processed ones."""
    recs = [_e1("acc-f4-3", 3)]
    for accession, day in (("acc-f4-2", 2), ("acc-f4-1", 1)):
        rec = _e1(accession, day)
        st.fetch_and_store(rec, fetcher, dry_run=False)
        rec.submission_sha256 = None  # the interrupt marker: bytes on disk, nothing stamped
        recs.append(rec)
    st.save_records(recs, dry_run=False)


def test_ownership_limit_caps_downloads_but_not_repairs(make_fetcher, config):
    """``ownership --limit 0`` converges what is on disk and fetches nothing.

    The loop used to ``break`` at the cap, so a curated-tier run with a small
    ``--limit`` never reached the half-processed filings behind it -- and those
    filings carry no ownership rows at all until they are repaired.
    """
    st = Storage(config)
    fetcher = make_fetcher({"form4sub.txt": FORM4_SUBMISSION})
    _ownership_corpus(st, fetcher)

    rep = process_ownership(["320193"], dry_run=False, limit=0, config=config,
                            fetcher=fetcher, storage=st)

    assert rep.downloaded == 0 and rep.repaired == 2
    assert rep.parsed_insider == 2, "a repaired filing is parsed like any other"
    by_acc = {r.accession: r for r in st.load_manifest("320193").values()}
    assert by_acc["acc-f4-2"].submission_sha256 and by_acc["acc-f4-1"].submission_sha256
    assert not by_acc["acc-f4-3"].submission_sha256, "the new download stays capped"


def test_ownership_limit_leaves_complete_unparsed_filings_behind_the_cap(
        make_fetcher, config):
    """The boundary the ``--limit`` help states: past the cap only a REPAIR is
    let through (it costs no network), and a filing that is already complete on
    disk is not a repair -- it is skipped, ownership rows and all, until a run
    without the cap reaches it. ``--limit 0`` therefore converges the
    half-processed filings, not everything on disk.
    """
    st = Storage(config)
    fetcher = make_fetcher({"form4sub.txt": FORM4_SUBMISSION})
    rec = _e1("acc-f4-9", 9)
    st.fetch_and_store(rec, fetcher, dry_run=False)  # complete: bytes + sha256
    st.save_records([rec], dry_run=False)
    assert rec.submission_sha256, "the filing is complete on disk, so no repair is due"

    capped = process_ownership(["320193"], dry_run=False, limit=0, config=config,
                               fetcher=fetcher, storage=st)
    assert capped.parsed_insider == 0 and capped.repaired == 0
    assert not (config.ownership_dir / "0000320193.jsonl").exists()

    uncapped = process_ownership(["320193"], dry_run=False, config=config,
                                 fetcher=fetcher, storage=st)
    assert uncapped.parsed_insider == 1, "an uncapped run parses it"
    assert (config.ownership_dir / "0000320193.jsonl").exists()


def test_an_ownership_summary_keeps_the_hash_of_the_filed_primary(make_fetcher, config):
    # The summary HTML supersedes the decomposed Form 4 XML on disk; the contract's sha256
    # stays the hash of the document as the SEC served it, stamped at download.
    import hashlib

    from company_corpus.storage import primary_document
    st = Storage(config)
    _seed(st, cik="320193", form_type=FormType.E1, sec_form="4", accession="acc-f4",
          company="Apple Inc.", primary_doc_url="https://x/form4.xml",
          submission_url="https://sec/form4sub.txt")
    fetcher = make_fetcher({"form4sub.txt": FORM4_SUBMISSION})
    process_ownership(["320193"], dry_run=False, config=config, fetcher=fetcher, storage=st)
    e1 = next(iter(st.load_manifest("320193").values()))
    filed = primary_document(e1, FORM4_SUBMISSION)
    assert e1.primary_sha256 == hashlib.sha256(filed.text.encode("utf-8")).hexdigest()
    assert e1.primary_path.endswith(".primary.html")
    summary = (config.data_dir / e1.primary_path).read_bytes()
    assert hashlib.sha256(summary).hexdigest() != e1.primary_sha256


# ---- 13F value unit: the SEC rule keys on the filing date (TASK-52.3) ----
# Form 13F FAQ Q62: every report filed on or after 2023-01-03, amendments of earlier
# quarters included, uses the amended form, whose values are whole dollars (Q36).
def test_value_unit_keys_on_the_filing_date_not_the_quarter():
    from company_corpus.ownership import thirteenf_value_unit

    # A 13F-HR/A for 2022 Q1 filed in 2023 is in dollars, not thousands.
    assert thirteenf_value_unit(date(2023, 2, 1), date(2022, 3, 31)) == "USD"
    assert thirteenf_value_unit(date(2022, 11, 14), date(2022, 9, 30)) == "USD_thousands"
    assert thirteenf_value_unit(date(2023, 1, 2), date(2022, 9, 30)) == "USD_thousands"
    assert thirteenf_value_unit(date(2023, 1, 3), date(2022, 9, 30)) == "USD"


def test_value_unit_without_a_filing_date_never_guesses_thousands():
    from company_corpus.ownership import thirteenf_value_unit

    # A quarter ending 2022-12-31 or later can only be filed from 2023-01-03 on.
    assert thirteenf_value_unit(None, date(2022, 12, 31)) == "USD"
    assert thirteenf_value_unit(None, date(2024, 6, 30)) == "USD"
    # An earlier quarter may be an original (thousands) or a later amendment (dollars).
    assert thirteenf_value_unit(None, date(2022, 9, 30)) == "unknown"
    assert thirteenf_value_unit(None, None) == "unknown"


def _undated_13f(st, cik: str, accession: str, period: date | None) -> None:
    st.save_records([FilingRecord(cik=cik, form_type=FormType.E2, sec_form="13F-HR",
                                  accession=accession, company="Berkshire",
                                  period_of_report=period,
                                  submission_url=f"https://sec/{accession}.txt")],
                    dry_run=False)


def _13f_units(config, cik: str) -> dict[str, str]:
    import json
    path = config.ownership_dir / f"{normalize_cik(cik)}.jsonl"
    return {r["accession"]: r["value_unit"]
            for r in map(json.loads, path.read_text().splitlines()) if r["doc_type"] == "E2"}


def test_a_13f_without_a_filing_date_keeps_its_issuer_and_the_next(make_fetcher, config):
    st = Storage(config)
    _seed(st, cik="320193", form_type=FormType.E1, sec_form="4", accession="acc-f4",
          company="Apple Inc.", primary_doc_url="https://x/form4.xml",
          submission_url="https://sec/form4sub.txt")
    _undated_13f(st, "320193", "acc-old", date(2022, 9, 30))
    _undated_13f(st, "320193", "acc-new", date(2023, 3, 31))
    _undated_13f(st, "789019", "acc-next", None)

    bare = THIRTEENF_SUBMISSION  # its SEC header carries no FILED AS OF DATE
    fetcher = make_fetcher({"form4sub.txt": FORM4_SUBMISSION, "acc-old.txt": bare,
                            "acc-new.txt": bare, "acc-next.txt": bare})
    rep = process_ownership(["320193", "789019"], dry_run=False, config=config,
                            fetcher=fetcher, storage=st)

    assert rep.parsed_insider == 1 and rep.parsed_13f == 3
    assert _13f_units(config, "320193") == {"acc-old": "unknown", "acc-new": "USD"}
    assert _13f_units(config, "789019") == {"acc-next": "unknown"}
    rec = next(r for r in st.load_manifest("320193").values() if r.accession == "acc-new")
    summary = (config.data_dir / rec.text_path).read_text()
    assert "(unit USD)" in summary, "the text a reader sees names the unit"


def test_the_submission_header_dates_an_undated_13f(make_fetcher, config):
    st = Storage(config)
    _undated_13f(st, "320193", "acc-amend", date(2022, 3, 31))
    _undated_13f(st, "320193", "acc-orig", date(2022, 3, 31))
    header = "<SEC-HEADER>\nACCESSION NUMBER:\t\tx\nFILED AS OF DATE:\t\t{}\n</SEC-HEADER>"
    amend = THIRTEENF_SUBMISSION.replace("<SEC-HEADER></SEC-HEADER>", header.format("20230215"))
    orig = THIRTEENF_SUBMISSION.replace("<SEC-HEADER></SEC-HEADER>", header.format("20220512"))
    fetcher = make_fetcher({"acc-amend.txt": amend, "acc-orig.txt": orig})
    process_ownership(["320193"], dry_run=False, config=config, fetcher=fetcher, storage=st)
    # An amendment of 2022 Q1 filed in 2023 is in dollars; the original is in thousands.
    assert _13f_units(config, "320193") == {"acc-amend": "USD", "acc-orig": "USD_thousands"}


def test_submission_filed_date():
    from company_corpus.ownership import submission_filed_date

    assert submission_filed_date("<SEC-HEADER>\nFILED AS OF DATE:\t\t20230215\n") \
        == date(2023, 2, 15)
    assert submission_filed_date("<SEC-HEADER></SEC-HEADER>") is None
    assert submission_filed_date("FILED AS OF DATE: 20231399") is None
    assert submission_filed_date("FILED AS OF DATE:\r\n20230215\n") is None
    # A body line after the header never dates the submission.
    assert submission_filed_date("<SEC-HEADER>\n</SEC-HEADER>\nFILED AS OF DATE: 20220512\n") \
        is None
