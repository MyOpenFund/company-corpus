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
    assert filing_sics(rows) == {"a": (date(2023, 1, 1), "6211")}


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
