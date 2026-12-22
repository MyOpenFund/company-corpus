from __future__ import annotations

import json

import pytest

from company_corpus.cli import main
from company_corpus.config import Config
from company_corpus.indices import sp500_changes, sp500_current, sp500_membership
from company_corpus.universe import Issuer, Universe, issuers_from_sp500

# Canned Wikipedia-style pages: the current-constituents table (with CIK), and the
# multi-header changes table, which has a page of its own (seen in December 2026).
LIST_HTML = """
<table class="wikitable">
 <thead><tr><th>Symbol</th><th>Security</th><th>GICS Sector</th><th>CIK</th></tr></thead>
 <tbody>
  <tr><td>AAPL</td><td>Apple Inc.</td><td>IT</td><td>320193</td></tr>
  <tr><td>MSFT</td><td>Microsoft Corp</td><td>IT</td><td>789019</td></tr>
  <tr><td>BRK.B</td><td>Berkshire Hathaway</td><td>Financials</td><td>1067983</td></tr>
 </tbody>
</table>
"""
CHANGES_HTML = """
<table class="wikitable">
 <thead>
  <tr><th>Date</th><th colspan="2">Added</th><th colspan="2">Removed</th><th>Reason</th></tr>
  <tr><th>Date</th><th>Ticker</th><th>Security</th><th>Ticker</th><th>Security</th><th>Reason</th></tr>
 </thead>
 <tbody>
  <tr><td>June 20, 2023</td><td>AAPL</td><td>Apple Inc.</td><td>OLDCO</td><td>Old Company</td><td>M&amp;A</td></tr>
  <tr><td>March 15, 2012</td><td>MSFT</td><td>Microsoft Corp</td><td>ANCIENT</td><td>Ancient Co</td><td>Delisted</td></tr>
 </tbody>
</table>
"""

COMPANY_TICKERS = {
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
    # OLDCO still maps (simulating an active symbol); ANCIENT is absent (delisted).
    "1": {"cik_str": 999001, "ticker": "OLDCO", "title": "Old Company"},
}


def _fetcher(make_fetcher):
    return make_fetcher({"List_of_S": LIST_HTML, "Historical_components": CHANGES_HTML,
                         "company_tickers.json": COMPANY_TICKERS})


# Rows of the two real pages as served on 2026-12-21: a comment inside a ticker cell, header
# cells spanning two rows, and changes that only add or only remove (blank cells).
REAL_LIST_HTML = """
<table class="wikitable sortable" id="constituents"><tbody>
<tr><th>Symbol</th><th>Security</th><th>GICS Sector</th><th>GICS Sub-Industry</th>
<th>Headquarters Location</th><th>Date added</th><th>CIK</th><th>Founded</th></tr>
<tr><td>MMM</td><td>3M</td><td>Industrials</td><td>Industrial Conglomerates</td>
<td>Saint Paul, Minnesota</td><td>1957-03-04</td><td>0000066740</td><td>1902</td></tr>
<tr><td>BRK.B<!-- DO NOT CHANGE THIS TICKER --></td><td>Berkshire Hathaway</td>
<td>Financials</td><td>Multi-Sector Holdings</td><td>Omaha, Nebraska</td><td>2010-02-16</td>
<td>0001067983</td><td>1839</td></tr>
</tbody></table>
<table class="navbox"><tbody><tr><th>Energy</th><td>Chevron Corporation</td></tr></tbody></table>
"""
_REAL_CHANGES = [
    ("October 6, 2026", "", "", "CTVA", "Corteva"),
    ("October 1, 2026", "VYLR", "Vylor", "", ""),
    ("November 1, 2022", "ACGL", "Arch Capital Group", "TWTR", "Twitter"),
    ("January 10, 2022", "WTW", "Willis Towers Watson", "WLTW", "Willis Towers Watson"),
    ("June 7, 2019", "BMS", "Bemis", "MAT", "Mattel"),
    ("February 28, 2017", "INCY", "Incyte", "SE", "Spectra Energy"),
    ("July 1, 2016", "ALB", "Albemarle Corporation", "TE", "TECO Energy"),
    ("December 23, 2013", "FB", "Facebook", "TER", "Teradyne"),
    ("September 16, 2008", "HRS", "Harris Corporation", "LEH", "Lehman Brothers"),
]
REAL_CHANGES_HTML = """
<table class="wikitable sortable" id="changes"><tbody>
<tr><th data-sort-type="date" rowspan="2">Effective Date</th><th colspan="2">Added</th>
<th colspan="2">Removed</th><th rowspan="2">Reason</th><th rowspan="2">Refs</th></tr>
<tr><th>Ticker</th><th>Security</th><th>Ticker</th><th>Security</th></tr>
""" + "".join(
    "<tr>" + "".join(f"<td>{cell}</td>" for cell in row)
    + '<td>Market capitalization changes.</td><td><sup><a href="#cite">[6]</a></sup></td></tr>\n'
    for row in _REAL_CHANGES) + "</tbody></table>"

# Today's holders of those symbols: some are the removed company, some took the symbol over.
REAL_TICKERS = {str(i): row for i, row in enumerate([
    {"cik_str": 1755672, "ticker": "CTVA", "title": "Corteva, Inc."},
    {"cik_str": 1703399, "ticker": "SE", "title": "Sea Ltd"},
    {"cik_str": 1992243, "ticker": "TE", "title": "T1 Energy Inc."},
    {"cik_str": 97210, "ticker": "TER", "title": "TERADYNE, INC"},
    {"cik_str": 1001, "ticker": "FB", "title": "Some Other Fund"},
    {"cik_str": 1074952, "ticker": "NAN", "title": "NUVEEN NEW YORK QUALITY MUNICIPAL INCOME FUND"},
])}


def _real_fetcher(make_fetcher, changes=REAL_CHANGES_HTML):
    return make_fetcher({"List_of_S": REAL_LIST_HTML, "Historical_components": changes,
                         "company_tickers.json": REAL_TICKERS})


def test_sp500_current(make_fetcher):
    cur = sp500_current(_fetcher(make_fetcher))
    by = {c["ticker"]: c for c in cur}
    assert by["AAPL"]["cik"] == "0000320193"
    assert by["BRK-B"]["cik"] == "0001067983"  # BRK.B normalized
    assert by["MSFT"]["company"] == "Microsoft Corp"


def test_sp500_changes(make_fetcher):
    ch = sp500_changes(_fetcher(make_fetcher))
    assert {c["date"] for c in ch} == {"2023-06-20", "2012-03-15"}
    add23 = next(c for c in ch if c["date"] == "2023-06-20")
    assert add23["added"] == "AAPL" and add23["removed"] == "OLDCO"


def test_membership_union_and_dates(make_fetcher):
    members, changes = sp500_membership(_fetcher(make_fetcher))
    by = {m["ticker"]: m for m in members}
    assert set(by) == {"AAPL", "MSFT", "BRK-B", "OLDCO", "ANCIENT"}
    assert by["AAPL"]["last_seen"] == "current" and by["AAPL"]["first_seen"] == "2023-06-20"
    assert by["OLDCO"]["last_seen"] == "2023-06-20" and by["OLDCO"]["cik"] == ""
    assert by["BRK-B"]["first_seen"] == ""  # no add event in the changes table
    assert len(changes) == 2


def test_membership_window_excludes_old(make_fetcher):
    members, _ = sp500_membership(_fetcher(make_fetcher), start="2015")
    tickers = {m["ticker"] for m in members}
    assert "ANCIENT" not in tickers   # removed 2012, before window
    assert "OLDCO" in tickers          # removed 2023, in window


def test_issuers_from_sp500_current_only(make_fetcher):
    issuers, changes, unresolved = issuers_from_sp500(_fetcher(make_fetcher), current_only=True)
    assert len(issuers) == 3 and all(i.cik for i in issuers)
    assert changes == [] and unresolved == []
    assert all(i.last_seen == "current" for i in issuers)


def test_issuers_from_sp500_historical_resolves_and_flags(make_fetcher):
    issuers, changes, unresolved = issuers_from_sp500(_fetcher(make_fetcher))
    by = {i.ticker: i for i in issuers}
    assert by["OLDCO"].cik == "0000999001"   # resolved via SEC map
    assert by["ANCIENT"].cik == ""           # not in map -> unresolved
    assert unresolved == ["ANCIENT"]
    assert len(changes) == 2


def test_union_has_the_members_removed_on_the_page_the_changes_moved_to(make_fetcher):
    members, changes = sp500_membership(_real_fetcher(make_fetcher), start="2010")
    by = {m["ticker"]: m for m in members}
    assert len(changes) == len(_REAL_CHANGES)
    assert by["TWTR"]["last_seen"] == "2022-11-01"
    assert by["BRK-B"]["last_seen"] == "current"
    assert "LEH" not in by    # removed in 2008, before the window


def test_blank_ticker_cell_is_empty_not_a_ticker_named_nan(make_fetcher):
    changes = sp500_changes(_real_fetcher(make_fetcher))
    assert (changes[0]["added"], changes[0]["removed"]) == ("", "CTVA")
    assert (changes[1]["added"], changes[1]["removed"]) == ("VYLR", "")
    members, _ = sp500_membership(_real_fetcher(make_fetcher))
    assert not {"NAN", ""} & {m["ticker"] for m in members}


@pytest.mark.parametrize("page", [
    REAL_LIST_HTML,                                                      # no changes table
    REAL_CHANGES_HTML[:REAL_CHANGES_HTML.index("<tr><td>")] + "</table>",  # headers only
    CHANGES_HTML.replace("June 20, 2023", "n/a").replace("March 15, 2012", "n/a"),  # no date
])
def test_no_dated_change_is_an_error_not_todays_members(make_fetcher, page):
    with pytest.raises(ValueError, match="changes table"):
        sp500_membership(_real_fetcher(make_fetcher, changes=page))


def test_removed_member_takes_the_cik_of_its_ticker_only_under_its_own_name(make_fetcher):
    issuers, _, unresolved = issuers_from_sp500(_real_fetcher(make_fetcher))
    cik = {i.ticker: i.cik for i in issuers}
    assert cik["CTVA"] == "0001755672" and cik["TER"] == "0000097210"  # same company
    assert cik["SE"] == ""   # Spectra Energy, not Sea Ltd
    assert cik["TE"] == ""   # TECO Energy, not T1 Energy: one shared word is not a match
    assert cik["FB"] == ""   # left under another symbol, without a removal row
    assert {"SE", "TE", "FB", "TWTR"} <= set(unresolved)


@pytest.mark.parametrize("title, cik", [
    ("MATTEL INC /DE/", "0000063276"),
    ("MATTEL INC/NEW/", "0000063276"),
    ("MATTEL INC", "0000063276"),
    ("Materion Holdings Inc /DE/", ""),   # another company under the same ticker
    ("MATTEL HOLDINGS INC /DE/", ""),     # the tag goes, the rest of the name still counts
    ("MATTEL /DE/ FUNDING CORP", ""),     # only a tag at the end is a tag
    ("/DE/", ""),
])
def test_edgar_tag_after_the_name_is_not_part_of_it(make_fetcher, title, cik):
    fetcher = make_fetcher({
        "List_of_S": REAL_LIST_HTML, "Historical_components": REAL_CHANGES_HTML,
        "company_tickers.json": {"0": {"cik_str": 63276, "ticker": "MAT", "title": title}}})
    issuers, _, _ = issuers_from_sp500(fetcher)
    assert {i.ticker: i.cik for i in issuers}["MAT"] == cik


def test_a_member_that_changed_ticker_is_saved_once_and_current(make_fetcher, config):
    """FB sorts before META and WLTW before WTW, and the name tier gives each pair one CIK:
    the row of the older ticker must not push today's member out of the file."""
    today = [("GOOGL", "Alphabet Inc. (Class A)", "0001652044"),
             ("GOOG", "Alphabet Inc. (Class C)", "0001652044"),
             ("META", "Meta Platforms", "0001326801"),
             ("WTW", "Willis Towers Watson", "0001140536")]
    rows = "".join(f"<tr><td>{t}</td><td>{n}</td><td></td><td></td><td></td><td></td>"
                   f"<td>{c}</td><td></td></tr>" for t, n, c in today)
    page = REAL_LIST_HTML.replace("</tbody>", rows + "</tbody>", 1)
    fetcher = make_fetcher({"List_of_S": page, "Historical_components": REAL_CHANGES_HTML,
                            "company_tickers.json": REAL_TICKERS})
    issuers, changes, _ = issuers_from_sp500(fetcher, name_index={
        "FACEBOOK": {"0001326801"}, "WILLIS TOWERS WATSON": {"0001140536"}})
    assert {i.ticker: i.cik for i in issuers}["FB"] == "0001326801"   # the two rows do meet

    uni = Universe(config)
    uni.save("sp500", issuers)
    saved = uni.load("sp500")
    ciks = [i.cik for i in saved if i.cik]
    assert len(ciks) == len(set(ciks))
    assert {i.cik for i in saved if i.last_seen == "current"} == {
        c["cik"] for c in sp500_current(fetcher)}
    tickers = {i.ticker for i in saved}
    assert {"META", "WTW", "GOOG"} <= tickers and not {"FB", "WLTW", "GOOGL"} & tickers
    # What the older ticker's row said is still in the changes written next to the universe.
    assert "2013-12-23" in {c["date"] for c in changes if c["added"] == "FB"}


def test_current_member_without_a_cik_still_resolves_by_ticker(make_fetcher):
    """Membership and the ticker map are both of today, so the symbol is enough."""
    page = LIST_HTML.replace("<td>320193</td>", "<td></td>")
    fetcher = make_fetcher({"List_of_S": page, "company_tickers.json": {
        "0": {"cik_str": 320193, "ticker": "AAPL", "title": "A name spelled otherwise"}}})
    issuers, _, _ = issuers_from_sp500(fetcher, current_only=True)
    assert {i.ticker: i.cik for i in issuers}["AAPL"] == "0000320193"


def test_one_blank_cik_cell_does_not_change_the_other_ciks(make_fetcher):
    """The blank cell turns the whole CIK column into decimals (1067983.0)."""
    page = LIST_HTML.replace("<td>320193</td>", "<td></td>")
    cik = {c["ticker"]: c["cik"] for c in sp500_current(make_fetcher({"List_of_S": page}))}
    assert cik == {"AAPL": "", "MSFT": "0000789019", "BRK-B": "0001067983"}


def _build(monkeypatch, tmp_path, fetcher, *args) -> int:
    monkeypatch.setattr("company_corpus.cli.Fetcher", lambda cfg: fetcher)
    return main(["--data-dir", str(tmp_path / "data"), "build-universe", "--equity-index",
                 "sp500", "--no-name-resolution", "--write", *args])


def _old_union(tmp_path) -> Universe:
    uni = Universe(Config(data_dir=tmp_path / "data"))
    uni.save("sp500", [Issuer("320193", "AAPL", "Apple Inc.", last_seen="current"),
                       Issuer("806085", "LEH", "Lehman Brothers", last_seen="2008-09-16")])
    return uni


def test_build_writes_the_union_and_its_changes(monkeypatch, tmp_path, make_fetcher):
    uni = _old_union(tmp_path)
    assert _build(monkeypatch, tmp_path, _real_fetcher(make_fetcher), "--since", "2010") == 0
    assert {"TWTR", "SE", "MMM"} <= {i.ticker for i in uni.load("sp500")}
    rows = uni.path("sp500_changes").read_text(encoding="utf-8").splitlines()
    assert len([json.loads(r) for r in rows]) == len(_REAL_CHANGES)


def test_build_without_a_changes_table_fails_and_keeps_the_file(
        monkeypatch, tmp_path, make_fetcher, capsys):
    uni = _old_union(tmp_path)
    before = uni.path("sp500").read_bytes()
    fetcher = _real_fetcher(make_fetcher, changes=REAL_LIST_HTML)
    assert _build(monkeypatch, tmp_path, fetcher, "--since", "2010") != 0
    assert uni.path("sp500").read_bytes() == before
    assert "changes table" in capsys.readouterr().err


def test_snapshot_does_not_replace_a_file_that_holds_removed_members(
        monkeypatch, tmp_path, make_fetcher, capsys):
    uni = _old_union(tmp_path)
    before = uni.path("sp500").read_bytes()
    fetcher = _real_fetcher(make_fetcher)
    assert _build(monkeypatch, tmp_path, fetcher, "--current-only") != 0
    assert uni.path("sp500").read_bytes() == before
    assert "--name" in capsys.readouterr().err
    # Under another name it is written, and a snapshot replaces a snapshot.
    for _ in range(2):
        assert _build(monkeypatch, tmp_path, fetcher, "--current-only", "--name", "sp500_now") == 0
    assert [i.ticker for i in uni.load("sp500_now")] == ["MMM", "BRK-B"]


@pytest.mark.parametrize("damage", ['{"cik": "0000320193", "tick', "[1, 2]\n", '{"cik": "n/a"}\n'])
def test_a_damaged_file_is_named_and_not_replaced(
        monkeypatch, tmp_path, make_fetcher, capsys, damage):
    path = _old_union(tmp_path).path("sp500")
    path.write_text(damage, encoding="utf-8")
    assert _build(monkeypatch, tmp_path, _real_fetcher(make_fetcher), "--since", "2010") != 0
    assert path.read_text(encoding="utf-8") == damage
    err = capsys.readouterr().err
    assert str(path) in err and "cannot be read" in err
