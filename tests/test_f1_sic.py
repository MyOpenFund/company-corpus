"""TASK-178: F1 takes each period's SIC as of the filing that dates it (sub.txt), not today's."""
from __future__ import annotations

import json
from datetime import date

import pytest

from company_corpus.config import Config
from company_corpus.opendata.statements import filing_sics, sic_as_of, statements_path
from company_corpus.sources.edgar_xbrl import EdgarXBRL


def _row(accn, filed, sic, form="10-K"):
    return {"accn": accn, "form": form, "period": "20230930", "filed": filed,
            "accepted": f"{filed[:4]}-{filed[4:6]}-{filed[6:]} 17:00:00.0", "statement": "IS",
            "tag": "Revenues", "version": "us-gaap/2023", "plabel": "", "report": 4, "line": 1,
            "sic": sic}


def test_filing_sics_keeps_one_valid_code_per_filing():
    rows = [_row("a", "20230101", "6211"), _row("a", "20230101", "6211"),
            _row("b", "20230501", ""), _row("c", "20230601", "0000"), _row("d", "20230701", "62")]
    assert filing_sics(rows) == {"a": (date(2023, 1, 1), "2023-01-01 17:00:00.0", "6211"),
                                 "d": (date(2023, 7, 1), "2023-07-01 17:00:00.0", "0062")}


def test_non_ascii_digits_are_no_code():
    """str.isdigit and \\d accept full-width and other Unicode digits; a SIC is four ASCII digits."""
    assert filing_sics([_row("a", "20230101", "３５７１"), _row("b", "20230101", "٣٥")]) == {}


def test_a_short_code_is_padded():
    """Agriculture codes start with 0 (0100): a code written as a number loses it."""
    assert filing_sics([_row("a", "20230101", "100")])["a"][2] == "0100"


def test_same_day_filings_order_by_acceptance_not_accession():
    early, late = _row("zzz", "20230301", "6211"), _row("aaa", "20230301", "6022")
    early["accepted"], late["accepted"] = "2023-03-01 09:00:00.0", "2023-03-01 16:00:00.0"
    assert sic_as_of(filing_sics([early, late]), "x", date(2023, 3, 2)) == ("6022", "earlier")


def test_rows_from_before_the_sic_column_give_nothing():
    rows = [{k: v for k, v in _row("a", "20230101", "6211").items() if k != "sic"}]
    assert filing_sics(rows) == {}


@pytest.mark.parametrize("accession, day, expected", [
    ("b", date(2024, 2, 1), ("6022", "filing")),        # the dating filing's own code
    ("x", date(2023, 6, 1), ("6211", "earlier")),       # not in the bulk files: latest before
    ("x", date(2024, 3, 1), ("6022", "earlier")),
    ("x", date(2023, 1, 1), ("6211", "earlier")),       # filed the same day counts
    ("x", date(2022, 12, 31), (None, "none")),          # nothing known yet: never a later code
])
def test_sic_as_of_is_point_in_time(accession, day, expected):
    """A broker (6211) that became a bank holding company (6022) in its 2024 10-K."""
    sics = filing_sics([_row("a", "20230101", "6211"), _row("b", "20240201", "6022")])
    assert sic_as_of(sics, accession, day) == expected


def _write_statements(config, cik, rows):
    path = statements_path(config, cik)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")


def _summaries(fetcher, config):
    src = EdgarXBRL(fetcher=fetcher, config=config)
    _, summaries = src.period_summaries("320193")
    return {(s.frequency, s.period_end.isoformat()): s for s in summaries}, src.coverage


def test_each_period_takes_the_sic_of_the_filing_that_dates_it(xbrl_fetcher, config):
    """Today's SIC (submissions) is 3571; the 10-Q that dates Q3 was filed under 6022 (a bank
    holding company), the 10-K under 3571: the quarter is financial, the year is not."""
    _write_statements(config, "320193", [_row("acc-q3-23", "20231027", "6022", form="10-Q"),
                                         _row("acc-fy23", "20231101", "3571")])
    by, coverage = _summaries(xbrl_fetcher, config)
    q, fy = by[("quarterly", "2023-09-30")], by[("annual", "2023-09-30")]
    assert (q.sic, q.is_financial) == ("6022", True)
    assert (fy.sic, fy.is_financial) == ("3571", False)
    assert coverage["sic:filing"] == 2


def test_a_period_without_a_known_code_falls_back_to_todays_by_default(xbrl_fetcher, config):
    _write_statements(config, "320193", [_row("other", "20240101", "6022")])   # filed later
    by, coverage = _summaries(xbrl_fetcher, config)
    assert {s.sic for s in by.values()} == {"3571"}                # never the later 6022
    assert coverage["sic:current_fallback"] == 2


def test_the_unknown_fallback_leaves_the_sector_unknown(xbrl_fetcher, tmp_path):
    config = Config(data_dir=tmp_path / "data", f1_sic_fallback="unknown")
    by, coverage = _summaries(xbrl_fetcher, config)               # no statements file at all
    assert all(s.sic is None and s.is_financial is None for s in by.values())
    assert coverage["sic:unknown"] == 2


def test_an_invalid_fallback_is_refused(tmp_path):
    with pytest.raises(ValueError, match="f1_sic_fallback"):
        Config(data_dir=tmp_path, f1_sic_fallback="latest")


def test_a_restated_block_takes_the_sic_of_its_own_first_filing(config):
    """TASK-62's restated block is dated by the first filing carrying the restated figures: its
    sector is that filing's, and its F1 rows say so."""
    from company_corpus.financials import PeriodSummary, normalized_rows

    def summary(accn, day, currency):
        return PeriodSummary(period_end=date(2023, 9, 30), frequency="annual", publication_date=day,
                             sec_form="10-K", accession=accn, company="A", company_current="A",
                             values={"revenue": {"value": 100, "unit": currency, "label": "Revenue"}},
                             currency=currency, sic="9999", debt_rule="concepts")

    s = summary("acc-fy23", date(2023, 11, 1), "GBP")
    s.restated = summary("acc-fy24", date(2024, 11, 1), "USD")
    src = EdgarXBRL(fetcher=None, config=config)
    rows = [_row("acc-fy23", "20231101", "3571"), _row("acc-fy24", "20241101", "6022")]
    src._point_in_time_sic([s], rows, current="9999")
    assert (s.sic, s.restated.sic, s.restated.is_financial) == ("3571", "6022", True)
    out = normalized_rows("320193", s)
    assert {(r["kind"], r["sic"], r["is_financial"]) for r in out} >= {
        ("reported", "3571", False), ("restated", "6022", True)}


@pytest.mark.parametrize("current", ["３５７１", "", "0000", 3571, None])
def test_an_invalid_current_sic_leaves_the_sector_unknown(xbrl_fetcher, config, current, monkeypatch):
    """The fallback code from the submissions JSON is checked like a bulk one: no valid four ASCII
    digits, no code, and the sector is unknown rather than 'not financial'."""
    from company_corpus.sources import edgar_xbrl as mod

    real = mod.EdgarXBRL._former_names
    monkeypatch.setattr(mod.EdgarXBRL, "_former_names",
                        lambda self, cik: {**real(self, cik), "sic": current})
    by, coverage = _summaries(xbrl_fetcher, config)
    assert all(s.sic is None and s.is_financial is None for s in by.values())
    assert coverage["sic:unknown"] == 2


def test_a_padded_current_sic_is_normalised(xbrl_fetcher, config, monkeypatch):
    from company_corpus.sources import edgar_xbrl as mod

    real = mod.EdgarXBRL._former_names
    monkeypatch.setattr(mod.EdgarXBRL, "_former_names",
                        lambda self, cik: {**real(self, cik), "sic": " 6022 "})
    by, _ = _summaries(xbrl_fetcher, config)
    assert {(s.sic, s.is_financial) for s in by.values()} == {("6022", True)}


@pytest.mark.parametrize("sic, expected", [("6022", True), (" 6022 ", True), ("3571", False), ("６０２２", False),
                                           ("+6022", False), ("6_022", False), (None, False)])
def test_is_financial_reads_ascii_digits_only(sic, expected):
    from company_corpus.financials import _is_financial

    assert _is_financial(sic) is expected
