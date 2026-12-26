"""One live entry point for the statement positions (TASK-66; spec "company-corpus — Live entry
point", v2): ``statement_positions`` and ``is_sec_down``, and ``issuer_tables`` unchanged."""
import json
import os
from collections import Counter
from pathlib import Path

import pytest

pytest.importorskip("open_data_store")

from company_corpus.live import issuer as live_issuer
from company_corpus.live.sec import (
    SecHttpError,
    SecNotAFile,
    SecNotFound,
    SecRefused,
    SecUnavailable,
)
from tests.opendata.sic_contract import set_sic_contract
from tests.live.test_issuer_tables import (
    CIK,
    K23,
    K24,
    NOW,
    POSITIONS,
    Q24,
    FakeSec,
    _corpus,
    _live,
)

GOLDEN = Path(__file__).parent.parent / "fixtures" / "live" / "issuer_tables_golden.json"


def _positions_with(failures: dict):
    """``filing_positions`` serving POSITIONS, raising ``failures[accession]`` where set."""
    def positions(ref, sec, *, counters=None, max_schemas=4):
        if ref.accession in failures:
            raise failures[ref.accession]
        counters["positions:seen"] += 1
        return [dict(r) for r in POSITIONS.get(ref.accession, [])]
    return positions


def _snapshot(t) -> dict:
    return {
        "tables": {name: json.loads(json.dumps(getattr(t, name).to_pylist(), default=str))
                   for name in ("entity_observations", "fundamentals", "filings",
                                "filing_statements")},
        "schemas": {name: str(getattr(t, name).schema)
                    for name in ("entity_observations", "fundamentals", "filings",
                                 "filing_statements")},
        "counters": dict(sorted(t.counters.items())),
        "latest": t.latest_filing.accession if t.latest_filing else None,
    }


CASES = {
    "plain": {},
    "failures": {Q24: SecUnavailable("throttled"), K23: SecHttpError(410, "gone")},
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_issuer_tables_output_is_frozen(config, monkeypatch, case):
    """Frozen on main before the refactor: tables, schemas, counters and latest filing, under the
    contract of that day (without ``sic``)."""
    set_sic_contract(monkeypatch, live_issuer, present=False)
    monkeypatch.setattr(live_issuer, "filing_positions", _positions_with(CASES[case]))
    got = _snapshot(_live(config, FakeSec(_corpus(config))))
    if os.environ.get("WRITE_GOLDEN"):
        stored = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
        stored[case] = got
        GOLDEN.write_text(json.dumps(stored, indent=1, sort_keys=True) + "\n")
    assert got == json.loads(GOLDEN.read_text())[case]


# ---- is_sec_down: the one rule for "a filing left blind could change a figure" ----
@pytest.mark.parametrize("exc, down", [
    (SecUnavailable("x"), True), (SecRefused("x"), True),
    (SecHttpError(400, "x"), True), (SecHttpError(401, "x"), True),
    (SecHttpError(403, "rate limited"), True), (SecHttpError(410, "x"), False),
    (SecNotAFile("u", "x"), True), (SecNotFound("x"), False), (ValueError("x"), False)])
def test_is_sec_down(exc, down):
    from company_corpus.live.sec import is_sec_down
    assert is_sec_down(exc) is down


# ---- statement_positions ----
def _archive(config):
    from company_corpus.live.filings import fetch_submissions
    sec = FakeSec(_corpus(config))
    return fetch_submissions(CIK, sec, max_age_s=None, now=NOW), sec


def _sp(config, monkeypatch, failures=None, **kw):
    from company_corpus.live.issuer import statement_positions
    monkeypatch.setattr(live_issuer, "filing_positions", _positions_with(failures or {}))
    archive, sec = _archive(config)
    return statement_positions(archive, sec, config=config, now=NOW, **kw)


def test_the_window_gives_issuer_tables_own_statements_and_counters(config, monkeypatch):
    golden = json.loads(GOLDEN.read_text())["plain"]
    res = _sp(config, monkeypatch, on_sec_down="blind")
    assert json.loads(json.dumps(res.table.to_pylist(), default=str)) == \
        golden["tables"]["filing_statements"]
    assert str(res.table.schema) == golden["schemas"]["filing_statements"]
    assert res.selected == [K24, Q24, K23] and res.blind == {}
    # positions:* and statement_rows counters; the issuer's other tables are not built here
    assert res.counters == Counter({"positions:seen": 3, "filing_not_in_manifest": 4})


def test_an_accession_subset_is_the_full_table_filtered_in_order(config, monkeypatch):
    full = _sp(config, monkeypatch).table.to_pylist()
    sub = _sp(config, monkeypatch, accessions={K23, K24, "0000000042-99-999999"})
    assert sub.table.to_pylist() == [r for r in full if r["filing_ref"] in {K23, K24}]
    assert sub.selected == [K24, K23], "unknown accessions are skipped"


def test_an_empty_selection_makes_no_request(config, monkeypatch):
    calls = []
    monkeypatch.setattr(live_issuer, "filing_positions",
                        lambda ref, sec, **kw: calls.append(ref) or [])
    from company_corpus.live.issuer import statement_positions
    archive, sec = _archive(config)
    for kw in ({"accessions": set()}, {"forms": ()}):
        res = statement_positions(archive, sec, config=config, now=NOW, **kw)
        assert res.table.num_rows == 0 and res.selected == [] and "known_at" in res.table.schema.names
    assert calls == []


def test_accessions_and_a_period_together_are_refused(config, monkeypatch):
    from datetime import date
    with pytest.raises(ValueError, match="accessions"):
        _sp(config, monkeypatch, accessions={K24}, period_from=date(2024, 1, 1))


def test_forms_restrict_the_accessions(config, monkeypatch):
    res = _sp(config, monkeypatch, accessions={K24, Q24}, forms=("10-K",))
    assert res.selected == [K24]


@pytest.mark.parametrize("exc", [SecUnavailable("throttled"), SecHttpError(400, "x"),
                                 SecHttpError(401, "x"), SecHttpError(403, "rate limited"),
                                 SecNotAFile("https://www.sec.gov/x/index.json", "an HTML page")])
def test_raise_propagates_the_sec_down_failures_with_the_accession(config, monkeypatch, exc):
    with pytest.raises(type(exc)) as info:
        _sp(config, monkeypatch, failures={Q24: exc})  # "raise" is the default
    assert info.value is exc and info.value.accession == Q24


@pytest.mark.parametrize("exc", [SecUnavailable("throttled"), SecHttpError(403, "x"),
                                 SecHttpError(410, "gone"), SecNotFound("gone"),
                                 SecNotAFile("https://www.sec.gov/x/index.json", "empty")])
def test_blind_counts_every_fetch_failure(config, monkeypatch, exc):
    res = _sp(config, monkeypatch, failures={Q24: exc}, on_sec_down="blind")
    assert res.counters["positions:fetch_failed"] == 1
    assert Q24 not in set(res.table.column("filing_ref").to_pylist())
    assert res.blind[Q24].startswith("positions:fetch_failed " + type(exc).__name__)


@pytest.mark.parametrize("exc", [SecHttpError(410, "gone"), SecNotFound("gone")])
def test_raise_leaves_a_vanished_filing_blind(config, monkeypatch, exc):
    res = _sp(config, monkeypatch, failures={Q24: exc})
    assert res.blind == {Q24: "positions:fetch_failed " + type(exc).__name__
                         + (" 410" if isinstance(exc, SecHttpError) else "")}
    assert set(res.table.column("filing_ref").to_pylist()) == {K24, K23}


def test_a_filing_without_positions_files_is_reported_blind(config, monkeypatch):
    def positions(ref, sec, *, counters=None, max_schemas=4):
        if ref.accession == Q24:
            counters["positions:no_index"] += 1
            return []
        return [dict(r) for r in POSITIONS.get(ref.accession, [])]
    monkeypatch.setattr(live_issuer, "filing_positions", positions)
    from company_corpus.live.issuer import statement_positions
    archive, sec = _archive(config)
    res = statement_positions(archive, sec, config=config, now=NOW)
    assert res.blind == {Q24: "positions:no_index"}


@pytest.mark.parametrize("on_sec_down", ["raise", "blind"])
def test_refused_always_propagates(config, monkeypatch, on_sec_down):
    with pytest.raises(SecRefused):
        _sp(config, monkeypatch, failures={K24: SecRefused("undeclared")}, on_sec_down=on_sec_down)


def test_an_unknown_mode_is_refused(config, monkeypatch):
    with pytest.raises(ValueError, match="on_sec_down"):
        _sp(config, monkeypatch, on_sec_down="ignore")


def test_max_schemas_reaches_filing_positions(config, monkeypatch):
    seen = []
    monkeypatch.setattr(live_issuer, "filing_positions",
                        lambda ref, sec, *, counters=None, max_schemas=4: seen.append(max_schemas) or [])
    from company_corpus.live.issuer import statement_positions
    archive, sec = _archive(config)
    statement_positions(archive, sec, config=config, now=NOW, max_schemas=7)
    assert seen and set(seen) == {7}


# ---- fix wave (code review of #52) ----
def test_a_filing_whose_rows_are_all_dropped_is_reported_blind(config, monkeypatch):
    def positions(ref, sec, *, counters=None, max_schemas=4):
        rows = [dict(r) for r in POSITIONS.get(ref.accession, [])]
        if ref.accession == Q24:
            for r in rows:
                r["period"] = ""  # no report date: statement_rows drops every row
        return rows
    monkeypatch.setattr(live_issuer, "filing_positions", positions)
    from company_corpus.live.issuer import statement_positions
    archive, sec = _archive(config)
    res = statement_positions(archive, sec, config=config, now=NOW)
    assert Q24 in res.selected and Q24 not in set(res.table.column("filing_ref").to_pylist())
    assert res.blind == {Q24: "statements_dropped:bad_period"}


def test_select_filings_is_the_selection_statement_positions_makes(config, monkeypatch):
    from company_corpus.live.issuer import select_filings
    archive, _ = _archive(config)
    refs = select_filings(archive, accessions=[K24, K24, K23, "0000000042-99-999999"])
    assert [r.accession for r in refs] == [K24, K23]
    res = _sp(config, monkeypatch, accessions=[K24, K24, K23])
    assert res.selected == [K24, K23]
    assert [r.accession for r in select_filings(archive)] == [K24, Q24, K23]
    assert select_filings(archive, forms=()) == []


def test_a_bare_string_or_none_forms_is_refused(config, monkeypatch):
    with pytest.raises(TypeError, match="accessions"):
        _sp(config, monkeypatch, accessions=K24)
    with pytest.raises(TypeError, match="forms"):
        _sp(config, monkeypatch, forms=None)


def test_the_window_equals_issuer_tables_on_the_same_bytes(config, monkeypatch):
    from datetime import date
    monkeypatch.setattr(live_issuer, "filing_positions", _positions_with({}))
    lo, hi = date(2024, 1, 1), date(2024, 12, 31)
    t = _live(config, FakeSec(_corpus(config)), positions_from=lo, positions_to=hi)
    res = _sp(config, monkeypatch, period_from=lo, period_to=hi, on_sec_down="blind")
    assert res.table.equals(t.filing_statements) and res.selected == [K24, Q24]


# ---- rule 3 of the 2026-12-23 review: a 200 answer that is not a filing is an error ----
class _HtmlArchives:
    """Serves the submissions as recorded and a 200 HTML page for every filing file."""

    def __init__(self, sec):
        self.sec = sec

    def get_bytes(self, url, *, max_age_s=None):
        if "/Archives/edgar/data/" in url:
            return b"<!DOCTYPE html><html><body>Your request is being processed</body></html>"
        return self.sec.get_bytes(url, max_age_s=max_age_s)


def test_raise_fails_when_the_sec_answers_200_with_a_page_that_is_not_a_filing(config):
    from company_corpus.live.issuer import statement_positions
    archive, sec = _archive(config)
    with pytest.raises(SecNotAFile) as info:
        statement_positions(archive, _HtmlArchives(sec), config=config, now=NOW)
    assert info.value.accession == K24 and info.value.url.endswith("/index.json")


def test_blind_keeps_such_a_filing_blind_and_says_why(config):
    from company_corpus.live.issuer import statement_positions
    archive, sec = _archive(config)
    res = statement_positions(archive, _HtmlArchives(sec), config=config, now=NOW,
                              on_sec_down="blind")
    assert res.table.num_rows == 0 and res.counters["positions:fetch_failed"] == 3
    assert res.blind == {a: "positions:fetch_failed SecNotAFile" for a in (K24, Q24, K23)}
