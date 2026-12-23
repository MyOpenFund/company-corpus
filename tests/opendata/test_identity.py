from datetime import date

import pytest

from company_corpus.config import DEFAULT_EDGAR_COUNTRY_CODES
from company_corpus.opendata.identity import identity_rows
from tests.opendata.factories import FETCHED, submissions_main, write_archive

CIK = "0000000042"


def _rows(config, **kw):
    a = write_archive(config, CIK, submissions_main(**kw))
    return identity_rows(a, country_codes=DEFAULT_EDGAR_COUNTRY_CODES)


def _by(rows, scheme):
    return sorted((r for r in rows if r["id_scheme"] == scheme), key=lambda r: r["valid_date"])


def test_current_name_country_and_constants(config):
    res = _rows(config, name="ACME CORP")
    (cik,) = _by(res.rows, "cik")
    assert cik == {
        "subject_scheme": "cik", "subject_value": CIK, "id_scheme": "cik", "id_value": CIK,
        "name": "ACME CORP", "country": "US", "valid_date": FETCHED.date(),
        "known_at": FETCHED, "known_at_kind": "collected", "source_code": "sec",
        "source_doc_id": None,
    }


def test_multi_class_issuer_gets_one_row_per_ticker(config):
    res = _rows(config, tickers=("GOOGL", "GOOG"))
    assert [(r["id_value"], r["name"], r["valid_date"]) for r in _by(res.rows, "ticker")] in (
        [("GOOG", None, FETCHED.date()), ("GOOGL", None, FETCHED.date())],
        [("GOOGL", None, FETCHED.date()), ("GOOG", None, FETCHED.date())],
    )
    assert {r["subject_value"] for r in res.rows} == {CIK}


def test_dated_former_names(config):
    res = _rows(config, name="META PLATFORMS, INC.",
                former=[("FACEBOOK INC", "2004-07-29T00:00:00.000Z", "2021-10-28T00:00:00.000Z")])
    assert [(r["name"], r["valid_date"]) for r in _by(res.rows, "cik")] == [
        ("FACEBOOK INC", date(2004, 7, 29)),
        ("META PLATFORMS, INC.", date(2021, 10, 28)),
    ]


def test_a_former_name_on_the_current_name_date_is_shadowed(config):
    # EDGAR data seen at Medtronic: a zero-length former name ending when the current one starts.
    res = _rows(config, name="MEDTRONIC PLC",
                former=[("MEDTRONIC LTD", "2015-01-15T00:00:00.000Z", "2015-01-15T00:00:00.000Z"),
                        ("MEDTRONIC HOLDINGS", "2014-07-14T00:00:00.000Z", "2014-11-21T00:00:00.000Z")])
    assert [(r["name"], r["valid_date"]) for r in _by(res.rows, "cik")] == [
        ("MEDTRONIC HOLDINGS", date(2014, 7, 14)),
        ("MEDTRONIC PLC", date(2015, 1, 15)),
    ]
    assert res.counters["former_name_shadowed"] == 1


def test_foreign_address_through_the_table_and_unknown_code(config):
    assert _by(_rows(config, foreign_code="L2").rows, "cik")[0]["country"] == "IE"
    res = _rows(config, foreign_code="Q9")
    assert _by(res.rows, "cik")[0]["country"] is None
    assert res.counters["country_unknown"] == 1 and res.counters["country_unknown:Q9"] == 1


def test_undated_former_name_is_counted_not_guessed(config):
    res = _rows(config, former=[("OLD NAME", None, "2020-01-01T00:00:00.000Z")])
    assert res.counters["former_name_undated"] == 1
    assert [r["name"] for r in _by(res.rows, "cik")] == ["ACME CORP"]


def test_rows_are_unique_on_the_natural_key(config):
    res = _rows(config, tickers=("ACME", "ACME", " "),
                former=[("A", "2001-01-01T00:00:00.000Z", "2002-01-01T00:00:00.000Z"),
                        ("B", "2001-01-01T00:00:00.000Z", "2003-01-01T00:00:00.000Z")])
    keys = [(r["id_scheme"], r["id_value"], r["valid_date"]) for r in res.rows]
    assert len(keys) == len(set(keys))
    assert ("B", date(2001, 1, 1)) in [(r["name"], r["valid_date"]) for r in res.rows]


# ``sic`` (TASK-6). The submissions JSON gives the CURRENT code only, so it is stated as of the
# archive's fetch day: never on a row dated earlier (a former name, the last name change).
def _sic_rows(config, *, now=None, **kw):
    a = write_archive(config, CIK, submissions_main(**kw), **({"now": now} if now else {}))
    return identity_rows(a, country_codes=DEFAULT_EDGAR_COUNTRY_CODES, with_sic=True)


def test_without_with_sic_rows_carry_no_sic_key(config):
    """The default output is today's, byte for byte, until the store's contract has ``sic``."""
    res = _rows(config, name="ACME CORP", sic="3571",
                former=[("OLD ACME", "2004-07-29T00:00:00.000Z", "2021-10-28T00:00:00.000Z")])
    assert all("sic" not in r for r in res.rows)
    assert [r["valid_date"] for r in _by(res.rows, "cik")] == [date(2004, 7, 29), date(2021, 10, 28)]


def test_sic_on_the_current_row_dated_at_the_fetch_day(config):
    res = _sic_rows(config, name="APPLE INC.", sic="3571")
    (cik,) = _by(res.rows, "cik")
    assert (cik["sic"], cik["valid_date"]) == ("3571", FETCHED.date())
    assert all(r["sic"] is None for r in _by(res.rows, "ticker"))


def test_a_sic_is_never_back_dated_to_the_last_name_change(config):
    """META's current name dates from 2021-10-28, but its SIC is only known as of the fetch: the
    2021 row gets none, and a CIK row at the fetch day states it (with the same name)."""
    res = _sic_rows(config, name="META PLATFORMS, INC.", sic="7370",
                    former=[("FACEBOOK INC", "2004-07-29T00:00:00.000Z", "2021-10-28T00:00:00.000Z")])
    assert [(r["name"], r["valid_date"], r["sic"]) for r in _by(res.rows, "cik")] == [
        ("FACEBOOK INC", date(2004, 7, 29), None),
        ("META PLATFORMS, INC.", date(2021, 10, 28), None),
        ("META PLATFORMS, INC.", FETCHED.date(), "7370"),
    ]
    (current, observed) = _by(res.rows, "cik")[1:]
    assert current["country"] == observed["country"] == "US"


def test_a_code_that_disappears_is_stated_absent_at_the_fetch_day(config):
    """A former-name issuer whose code is now empty: the fetch-day row says NULL, so an SCD2 built
    on an earlier observation's code ends there."""
    res = _sic_rows(config, name="META PLATFORMS, INC.", sic="",
                    former=[("FACEBOOK INC", "2004-07-29T00:00:00.000Z", "2021-10-28T00:00:00.000Z")])
    assert [(r["valid_date"], r["sic"]) for r in _by(res.rows, "cik")] == [
        (date(2004, 7, 29), None), (date(2021, 10, 28), None), (FETCHED.date(), None)]
    assert res.counters["sic_missing"] == 1


def test_a_name_change_on_the_fetch_day_takes_the_sic_on_its_own_row(config):
    day = FETCHED.date().isoformat() + "T00:00:00.000Z"
    res = _sic_rows(config, name="NEW ACME", sic="3571",
                    former=[("OLD ACME", "2004-07-29T00:00:00.000Z", day)])
    assert [(r["name"], r["valid_date"], r["sic"]) for r in _by(res.rows, "cik")] == [
        ("OLD ACME", date(2004, 7, 29), None), ("NEW ACME", FETCHED.date(), "3571")]



@pytest.mark.parametrize("raw, counter", [
    ("", "sic_missing"),                 # SPDR S&P 500 ETF Trust, iShares, Vanguard funds
    (None, "sic_missing"),
    ("  ", "sic_missing"),
    ("357", "sic_malformed"),
    ("35711", "sic_malformed"),
    ("36A1", "sic_malformed"),
    (3571, "sic_malformed"),             # EDGAR gives a string; a number is not trusted
    ("0000", "sic_malformed"),           # no such SIC code
    ("３５７１", "sic_malformed"),         # full-width digits: the store's sic_code check refuses them
    ("٣٥٧١", "sic_malformed"),             # Arabic-Indic digits, likewise
])
def test_no_sic_or_a_malformed_one_is_none_and_counted(config, raw, counter):
    res = _sic_rows(config, sic=raw)
    (cik,) = _by(res.rows, "cik")
    assert cik["sic"] is None and res.counters[counter] == 1


def test_an_absent_sic_field_is_counted_missing(config):
    res = _sic_rows(config)                      # payload without the key
    assert _by(res.rows, "cik")[0]["sic"] is None and res.counters["sic_missing"] == 1


def test_a_padded_sic_is_kept_trimmed(config):
    assert _by(_sic_rows(config, sic=" 6021 ").rows, "cik")[0]["sic"] == "6021"


def test_a_sic_change_shows_as_two_observations(config):
    """Two archives of one issuer fetched a year apart, SIC 6211 then 6022 (a broker turned bank
    holding company): each states its own code at its own fetch day; the older stays."""
    from datetime import datetime, timezone

    old = _sic_rows(config, sic="6211", now=datetime(2025, 11, 1, 9, 0, tzinfo=timezone.utc))
    new = _sic_rows(config, sic="6022")
    assert [(r["valid_date"], r["sic"]) for r in _by(old.rows, "cik")] == [(date(2025, 11, 1), "6211")]
    assert [(r["valid_date"], r["sic"]) for r in _by(new.rows, "cik")] == [(FETCHED.date(), "6022")]


def test_a_current_name_dated_after_the_fetch_gets_no_sic(config):
    res = _sic_rows(config, name="NEW ACME", sic="3571",
                    former=[("OLD ACME", "2004-07-29T00:00:00.000Z", "2027-01-01T00:00:00.000Z")])
    assert all(r["sic"] is None for r in res.rows) and res.counters["sic_undatable"] == 1
