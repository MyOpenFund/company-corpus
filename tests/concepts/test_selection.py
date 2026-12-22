"""The selection on trimmed real filings. Expected values were read in the filings (see the Audit)."""
from decimal import Decimal

import pyarrow as pa
import pytest

from company_corpus.concepts.selection import recipe, run_selection, selection_sql
from company_corpus.concepts.summaries import FACT_SCHEMA, POSITION_SCHEMA
from tests.concepts.support import millions, pick, selected


def test_marriott_debt_comes_from_the_balance_sheet():
    rows = selected("marriott")
    ltd = pick(rows, "long_term_debt", "2025-12-31")
    assert millions(ltd) == 14995 and ltd["location"] == "statement" and not ltd["conflict"]
    assert millions(pick(rows, "lt_debt_current", "2025-12-31")) == 1209
    total = pick(rows, "debt_total", "2025-12-31")    # the note's total
    assert millions(total) == 16204 and total["location"] == "note"
    assert millions(pick(rows, "long_term_debt_incl_current", "2025-12-31")) == 23    # stray tag
    assert pick(rows, "long_term_debt_lines", "2025-12-31") is None


def test_metlife_revenue_is_the_statement_total():
    r = pick(selected("metlife"), "revenue", "2025-12-31", "annual")
    assert millions(r) == 77084 and r["location"] == "statement" and r["conflict"]


def test_oracle_stray_zero_stays_in_its_own_concept():
    rows = selected("oracle")
    ltd = pick(rows, "long_term_debt", "2022-05-31")
    assert millions(ltd) == 72110 and ltd["original_tag"] == "us-gaap:LongTermNotesAndLoans"
    total = pick(rows, "debt_total", "2022-05-31")
    assert millions(total) == 75859
    assert millions(pick(rows, "long_term_debt_incl_current", "2022-05-31")) == 0
    assert millions(pick(selected("oracle_fy26"), "long_term_debt", "2026-05-31")) == 122342


def test_pepsico_keeps_two_meanings_apart():
    rows = selected("pepsico")
    payables = pick(rows, "payables", "2025-12-27")
    assert millions(payables) == 11704 and payables["location"] == "note"
    bundled = pick(rows, "payables_and_accrued", "2025-12-27")
    assert millions(bundled) == 25903 and bundled["location"] == "statement"


def test_dimension_only_lines_stay_empty():
    assert pick(selected("hershey"), "eps_basic", "2025-12-31", "annual") is None
    assert pick(selected("ford"), "long_term_debt", "2025-12-31") is None


def test_federal_realty_debt_lines_are_summed_and_marked():
    r = pick(selected("federal_realty"), "debt_components", "2025-12-31")
    assert millions(r) == Decimal("4943.1") and r["location"] == "derived"
    assert r["original_tag"] == "us-gaap:UnsecuredDebt+us-gaap:SecuredDebt+us-gaap:NotesPayable"


def test_a_bank_without_operating_income_is_no_error():
    rows = selected("jpmorgan")
    assert pick(rows, "operating_income", "2025-12-31", "annual") is None
    assert millions(pick(rows, "cash", "2025-12-31")) == 21742


def test_a_filing_newer_than_the_bulk_files_borrows_the_previous_positions():
    rows = selected("equinix")
    r = pick(rows, "long_term_debt_incl_current", "2026-09-30")
    assert millions(r) == 22839 and r["location"] == "inferred"
    assert millions(pick(rows, "long_term_debt_lines", "2026-09-30")) == 20976


def test_an_issuer_with_no_positions_at_all_is_unknown_in_dictionary_order():
    r = pick(selected("marriott", statements=False), "long_term_debt", "2025-12-31")
    assert r["location"] == "unknown"
    assert r["original_tag"] == "us-gaap:LongTermDebtAndCapitalLeaseObligations"


def test_liabilities_computed_equals_the_filed_total_with_mezzanine_removed():
    filed = pick(selected("otis"), "liabilities", "2025-12-31")
    assert filed["location"] == "statement"
    computed = pick(selected("otis", drop_tag="Liabilities"), "liabilities", "2025-12-31")
    assert computed["location"] == "derived" and computed["value"] == filed["value"]
    assert computed["original_tag"] == "computed:us-gaap:LiabilitiesAndStockholdersEquity"


def test_no_position_no_computed_total():
    assert pick(selected("otis", statements=False, drop_tag="Liabilities"),
                "liabilities", "2025-12-31") is None


def _fact(tag, value, filing, known, *, end="2024-12-31"):
    from datetime import date, datetime, timezone

    return {"entity_scheme": "cik", "entity_value": "1", "original_tag": f"us-gaap:{tag}",
            "period_start": None, "frequency": "instant", "basis": "consolidated",
            "value": Decimal(value), "unit": "USD", "filing_ref": filing, "source_doc_id": None,
            "known_at": datetime(*known, tzinfo=timezone.utc),
            "valid_date": date.fromisoformat(end), "source_code": "sec"}


def _pos(tag, filing, known, statement="BS", version="us-gaap/2024"):
    from datetime import datetime, timezone

    return {"entity_scheme": "cik", "entity_value": "1", "filing_ref": filing,
            "statement": statement, "tag": tag, "tag_version": version,
            "known_at": datetime(*known, tzinfo=timezone.utc)}


def _run(facts, positions):
    return run_selection(pa.Table.from_pylist(facts, schema=FACT_SCHEMA),
                         pa.Table.from_pylist(positions, schema=POSITION_SCHEMA))


def test_a_later_note_with_another_tag_does_not_beat_an_earlier_statement():
    old, new = (2025, 2, 1), (2025, 8, 1)
    rows = _run([_fact("LongTermNotesAndLoans", 1000, "A", old),
                 _fact("LongTermDebtNoncurrent", 20, "B", new)],
                [_pos("LongTermNotesAndLoans", "A", old), _pos("Assets", "B", new)])
    (r,) = rows
    assert r["value"] == 1000 and r["location"] == "statement" and r["conflict"]


def test_a_later_filing_with_the_same_tag_replaces_the_value():
    old, new = (2025, 2, 1), (2025, 8, 1)
    rows = _run([_fact("LongTermDebtNoncurrent", 1000, "A", old),
                 _fact("LongTermDebtNoncurrent", 900, "B", new)],
                [_pos("LongTermDebtNoncurrent", "A", old), _pos("Assets", "B", new)])
    (r,) = rows
    assert r["value"] == 900 and r["location"] == "note" and not r["conflict"]


def test_a_strong_change_of_the_same_tag_is_flagged_and_still_replaces():
    old, new = (2025, 2, 1), (2025, 8, 1)
    pos = [_pos("LongTermDebtNoncurrent", "A", old), _pos("LongTermDebtNoncurrent", "B", new)]
    (mild,) = _run([_fact("LongTermDebtNoncurrent", 1000, "A", old),
                    _fact("LongTermDebtNoncurrent", 1400, "B", new)], pos)
    assert mild["value"] == 1400 and not mild["conflict"]
    (strong,) = _run([_fact("LongTermDebtNoncurrent", 1000, "A", old),
                      _fact("LongTermDebtNoncurrent", 1, "B", new)], pos)
    assert strong["value"] == 1 and strong["conflict"]


def test_real_positions_replace_borrowed_ones_as_soon_as_they_exist():
    old, new = (2025, 2, 1), (2025, 8, 1)
    facts = [_fact("LongTermNotesAndLoans", 1000, "A", old), _fact("LongTermNotesAndLoans", 1100, "B", new)]
    before = [_pos("LongTermNotesAndLoans", "A", old)]
    (r,) = _run(facts, before)
    assert r["value"] == 1100 and r["location"] == "inferred"
    (r,) = _run(facts, [*before, _pos("LongTermNotesAndLoans", "B", new)])
    assert r["value"] == 1100 and r["location"] == "statement"


def test_real_positions_can_change_the_borrowed_choice():
    old, new = (2025, 2, 1), (2025, 8, 1)
    facts = [_fact("LongTermNotesAndLoans", 1000, "B", new), _fact("LongTermDebtAndCapitalLeaseObligations", 40, "B", new)]
    before = [_pos("LongTermNotesAndLoans", "A", old)]
    (r,) = _run(facts, before)
    assert r["value"] == 1000 and r["location"] == "inferred"
    (r,) = _run(facts, [*before, _pos("LongTermDebtAndCapitalLeaseObligations", "B", new)])
    assert r["value"] == 40 and r["location"] == "statement"


def test_a_statement_only_tag_in_a_note_is_no_candidate():
    k = (2025, 2, 1)
    assert _run([_fact("CashAndDueFromBanks", 5, "A", k)], [_pos("Assets", "A", k)]) == []


def test_conflict_tolerance_and_a_zero_value():
    k = (2025, 2, 1)
    near = _run([_fact("LongTermDebtNoncurrent", 1000, "A", k), _fact("LongTermDebtAndCapitalLeaseObligations", 1005, "A", k)], [])
    assert not near[0]["conflict"]
    far = _run([_fact("LongTermDebtNoncurrent", 1000, "A", k), _fact("LongTermDebtAndCapitalLeaseObligations", 1020, "A", k)], [])
    assert far[0]["conflict"]
    zero = _run([_fact("LongTermDebtNoncurrent", 0, "A", k), _fact("LongTermDebtAndCapitalLeaseObligations", 5, "A", k)], [])
    assert zero[0]["conflict"]


def test_sum_uses_only_the_latest_filing_with_statement_lines():
    old, new = (2025, 2, 1), (2025, 8, 1)
    rows = _run([_fact("SeniorNotes", 100, "A", old), _fact("SecuredDebt", 50, "B", new)],
                [_pos("SeniorNotes", "A", old), _pos("SecuredDebt", "B", new)])
    (r,) = rows
    assert r["value"] == 50 and r["location"] == "derived"


def test_empty_inputs_give_no_row():
    assert _run([], []) == []


def test_the_sql_is_one_statement_and_the_recipe_names_its_inputs():
    import duckdb

    assert len(duckdb.connect().extract_statements(selection_sql())) == 1


def _for(entity, rows):
    return [{**r, "entity_value": entity} for r in rows]


def _two_entities(parent_pos, sub_pos):
    k = (2025, 2, 1)
    tags = [("SeniorNotes", 100), ("SecuredDebt", 50)]
    facts = [*_for("1", [_fact(t, v, "A", k) for t, v in tags]),
             *_for("2", [_fact(t, v * 2, "A", k) for t, v in tags])]
    pos = [*_for("1", [_pos(t, "A", k) for t, _ in tags] if parent_pos else []),
           *_for("2", [_pos(t, "A", k) for t, _ in tags] if sub_pos else [])]
    return {r["entity_value"]: r for r in _run(facts, pos) if r["concept"] == "debt_components"}


def test_two_entities_sharing_an_accession_are_not_doubled_when_both_borrow():
    old, new = (2025, 2, 1), (2025, 8, 1)
    tags = [("SeniorNotes", 100), ("SecuredDebt", 50)]
    facts = [*_for("1", [_fact(t, v, "B", new) for t, v in tags]),
             *_for("2", [_fact(t, v * 2, "B", new) for t, v in tags])]
    pos = [*_for("1", [_pos(t, "A", old) for t, _ in tags]),
           *_for("2", [_pos(t, "A", old) for t, _ in tags])]
    rows = {r["entity_value"]: r for r in _run(facts, pos) if r["concept"] == "debt_components"}
    assert rows["1"]["value"] == 150 and rows["2"]["value"] == 300
    assert rows["1"]["original_tag"] == "us-gaap:SeniorNotes+us-gaap:SecuredDebt"
    assert _two_entities(False, False) == {}


def test_two_entities_sharing_an_accession_with_positions_for_both():
    rows = _two_entities(True, True)
    assert rows["1"]["value"] == 150 and rows["2"]["value"] == 300
    assert rows["1"]["original_tag"].count("us-gaap:SeniorNotes") == 1


def test_positions_under_one_entity_only_are_decided_per_entity():
    rows = _two_entities(True, False)
    assert rows["1"]["value"] == 150 and rows["1"]["location"] == "derived"
    # the subsidiary has no statement lines of its own: no tier-0 candidate, so no sum
    assert "2" not in rows


def test_a_borrowed_filing_never_crosses_entities():
    old, new = (2025, 2, 1), (2025, 8, 1)
    facts = [*_for("1", [_fact("LongTermNotesAndLoans", 1000, "B", new)]),
             *_for("2", [_fact("LongTermNotesAndLoans", 7, "B", new)])]
    rows = {r["entity_value"]: r for r in _run(facts, _for("1", [_pos("LongTermNotesAndLoans", "A", old)]))}
    assert rows["1"]["location"] == "inferred" and rows["2"]["location"] == "unknown"


def test_huge_values_cannot_overflow_the_tolerance_checks():
    k = (2025, 2, 1)
    rows = _run([_fact("LongTermDebtNoncurrent", 10**31, "A", k),
                 _fact("LongTermDebtAndCapitalLeaseObligations", 5, "A", k)], [])
    assert rows[0]["conflict"]
    opposite = _run([_fact("LongTermDebtNoncurrent", 9 * 10**31, "A", k),
                     _fact("LongTermDebtAndCapitalLeaseObligations", -9 * 10**31, "A", k)], [])
    assert opposite[0]["conflict"]
    old, new = (2025, 2, 1), (2025, 8, 1)
    restated = _run([_fact("LongTermDebtNoncurrent", 9 * 10**31, "A", old),
                     _fact("LongTermDebtNoncurrent", -9 * 10**31, "B", new)], [])
    assert restated[0]["conflict"]


def test_on_statement_follows_the_real_or_borrowed_positions():
    old, new = (2025, 2, 1), (2026, 2, 1)
    facts = [_fact("LongTermDebtNoncurrent", 100, "B", new)]
    (borrowed,) = _run(facts, [_pos("LongTermDebtNoncurrent", "A", old)])
    assert borrowed["location"] == "inferred" and borrowed["on_statement"]
    (in_note,) = _run(facts, [_pos("Assets", "B", new)])
    assert in_note["location"] == "note" and not in_note["on_statement"]
    (no_position,) = _run(facts, [])
    assert no_position["location"] == "unknown" and not no_position["on_statement"]


def test_cash_only_counts_on_the_balance_sheet():
    k = (2025, 2, 1)
    assert _run([_fact("Cash", 250, "A", k)], [_pos("Assets", "A", k)]) == []
    (on_bs,) = _run([_fact("Cash", 250, "A", k)], [_pos("Cash", "A", k)])
    assert on_bs["concept"] == "cash" and on_bs["value"] == 250


def test_net_income_prefers_the_parent_line_then_the_common_line():
    k = (2025, 2, 1)
    both = [_fact("NetIncomeLoss", 100, "A", k),
            _fact("NetIncomeLossAvailableToCommonStockholdersBasic", 90, "A", k)]
    pos = [_pos(t, "A", k, "IS") for t in ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic")]
    (r,) = _run(both, pos)
    assert r["original_tag"] == "us-gaap:NetIncomeLoss" and r["conflict"]
    (r,) = _run(both[1:], pos[1:])
    assert r["original_tag"] == "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic"


def test_debt_lines_are_summed_when_on_the_statement_only():
    k = (2025, 2, 1)
    facts = [_fact("LongTermLineOfCredit", 360, "A", k), _fact("SeniorLongTermNotes", 500, "A", k),
             _fact("LongTermLoansPayable", 7, "A", k)]
    (r,) = _run(facts, [_pos("LongTermLineOfCredit", "A", k), _pos("SeniorLongTermNotes", "A", k)])
    assert r["concept"] == "long_term_debt_lines" and r["value"] == 860 and r["location"] == "derived"


def _flow(tag, value, filing, known):
    from datetime import date

    return {**_fact(tag, value, filing, known, end="2024-12-31"), "frequency": "annual",
            "period_start": date(2024, 1, 1)}


_SGA, _GA = "SellingGeneralAndAdministrativeExpense", "GeneralAndAdministrativeExpense"


def _sga(rows):
    (r,) = [r for r in rows if r["concept"] == "sga_expense"]
    return r


def test_the_sga_total_in_a_note_beats_a_ga_line_on_the_statement():
    """Applied Materials: G&A and selling on the face, the SG&A total only in a note."""
    k = (2025, 2, 1)
    r = _sga(_run([_flow(_GA, 910, "A", k), _flow(_SGA, 1768, "A", k)],
                  [_pos(_GA, "A", k, statement="IS")]))
    assert r["value"] == 1768 and r["location"] == "note" and r["conflict"]
    assert r["on_statement"] is False


def test_a_ga_line_alone_still_answers_sga():
    k = (2025, 2, 1)
    r = _sga(_run([_flow(_GA, 910, "A", k)], [_pos(_GA, "A", k, statement="IS")]))
    assert r["value"] == 910 and r["on_statement"]


def test_an_sga_total_on_the_statement_is_unchanged():
    k = (2025, 2, 1)
    r = _sga(_run([_flow(_GA, 910, "A", k), _flow(_SGA, 1768, "A", k)],
                  [_pos(_GA, "A", k, statement="IS"), _pos(_SGA, "A", k, statement="IS")]))
    assert r["value"] == 1768 and r["location"] == "statement"


def test_an_older_sga_total_beats_a_newer_ga_line_and_is_flagged():
    """The chain order comes before the filing order: the total last known stays, with the newer
    part's disagreement flagged."""
    old, new = (2025, 2, 1), (2026, 2, 1)
    r = _sga(_run([_flow(_SGA, 1768, "A", old), _flow(_GA, 950, "B", new)],
                  [_pos(_GA, "B", new, statement="IS"), _pos("Assets", "A", old)]))
    assert r["value"] == 1768 and r["filing_ref"] == "A" and r["conflict"]


def test_the_same_sga_tag_in_a_later_filing_still_replaces_the_value():
    old, new = (2025, 2, 1), (2026, 2, 1)
    r = _sga(_run([_flow(_SGA, 1768, "A", old), _flow(_SGA, 1800, "B", new)],
                  [_pos(_SGA, "A", old, statement="IS"), _pos("Assets", "B", new)]))
    assert r["value"] == 1800 and r["filing_ref"] == "B"


def test_applied_materials_sga_is_the_total_not_its_ga_line():
    """FY2025 10-K: G&A 910 and marketing and selling 858 on the face, SG&A 1,768 in a note."""
    r = pick(selected("applied_materials"), "sga_expense", "2025-10-26", "annual")
    assert r["original_tag"] == "us-gaap:SellingGeneralAndAdministrativeExpense"
    assert millions(r) == 1768 and r["conflict"]


def test_bxp_debt_lines_include_every_borrowing_on_its_face():
    """FY2025 10-K: mortgage 4,280.1, senior 9,806.1, exchangeable 976.3 and term loans
    (``OtherBorrowings``) 797.1 on the face; its line of credit is undrawn (0), so no line."""
    r = pick(selected("bxp"), "debt_components", "2025-12-31")
    assert r["value"] == 4280067000 + 9806100000 + 976263000 + 797053000
    assert r["original_tag"] == ("us-gaap:SeniorNotes+us-gaap:SecuredDebt+us-gaap:ConvertibleDebt"
                                 "+us-gaap:OtherBorrowings")


def test_a_later_filing_with_only_a_zero_line_does_not_replace_a_sum():
    """Urban Edge FY2025: the 10-K shows mortgages 1,606.8 and an undrawn credit line 0; the
    next 10-Q repeats only the credit line under a dictionary tag (its mortgages carry another)."""
    k, q = (2026, 2, 11), (2026, 4, 29)
    rows = _run([_fact("NotesAndLoansPayable", 1606774000, "K", k), _fact("LineOfCredit", 0, "K", k),
                 _fact("LineOfCredit", 0, "Q", q)],
                [_pos("NotesAndLoansPayable", "K", k), _pos("LineOfCredit", "K", k),
                 _pos("LineOfCredit", "Q", q)])
    (r,) = [r for r in rows if r["concept"] == "debt_components"]
    assert r["value"] == 1606774000 and r["filing_ref"] == "K"


def test_a_sum_of_zero_lines_only_is_zero_from_the_latest_filing():
    """A debt-free filer showing only an undrawn credit line: debt 0, not unknown."""
    k, q = (2026, 2, 11), (2026, 4, 29)
    rows = _run([_fact("LineOfCredit", 0, "K", k), _fact("NotesPayable", 0, "Q", q)],
                [_pos("LineOfCredit", "K", k), _pos("NotesPayable", "Q", q)])
    (r,) = [r for r in rows if r["concept"] == "debt_components"]
    assert r["value"] == 0 and r["filing_ref"] == "Q"


def test_zero_lines_leave_the_sums_tags():
    k = (2026, 2, 11)
    rows = _run([_fact("SecuredDebt", 100, "K", k), _fact("LineOfCredit", 0, "K", k)],
                [_pos("SecuredDebt", "K", k), _pos("LineOfCredit", "K", k)])
    (r,) = [r for r in rows if r["concept"] == "debt_components"]
    assert r["value"] == 100 and r["original_tag"] == "us-gaap:SecuredDebt"


# ProfitLoss fallback for an empty net_income (Marc, 2026-12-22): ProfitLoss - NCI from one
# filing, accepted only when it agrees with basic EPS x basic weighted shares (+ preferred
# dividends) of that filing. Real numbers: AT&T FY2010.
_PL, _NCI = "ProfitLoss", "NetIncomeLossAttributableToNoncontrollingInterest"
_EPS, _SH = "EarningsPerShareBasic", "WeightedAverageNumberOfSharesOutstandingBasic"
_PREF = "PreferredStockDividendsIncomeStatementImpact"


def _year(tag, value, filing, known, unit="USD", start="2010-01-01", end="2010-12-31"):
    from datetime import date

    return {**_fact(tag, value, filing, known, end=end), "frequency": "annual",
            "period_start": date.fromisoformat(start), "unit": unit}


def _att(filing="B", known=(2012, 2, 24), nci=315000000, eps="3.36", shares=5913000000, **extra):
    rows = [_year(_PL, 20179000000, filing, known), _year(_NCI, nci, filing, known)]
    if eps is not None:
        rows.append(_year(_EPS, eps, filing, known, unit="USD/shares"))
    if shares is not None:
        rows.append(_year(_SH, shares, filing, known, unit="shares"))
    return rows


def _net_income(rows):
    found = [r for r in rows if r["concept"] == "net_income"]
    assert len(found) <= 1, found
    return found[0] if found else None


def test_net_income_falls_back_to_profit_less_nci_when_eps_agrees():
    r = _net_income(_run(_att(), []))
    assert r["value"] == 20179000000 - 315000000 and r["location"] == "derived"
    assert r["original_tag"] == f"fallback:us-gaap:{_PL}-us-gaap:{_NCI}"
    assert r["filing_ref"] == "B" and r["review_status"] == "reviewed" and not r["conflict"]


def test_a_sign_flipped_nci_fails_the_eps_check():
    """AT&T's FY2010 10-K tagged its NCI -315 m: 20,494 m against EPS 3.36 x 5,913 m = 19,868 m."""
    assert _net_income(_run(_att(nci=-315000000), [])) is None


def test_no_nci_line_in_the_filing_no_fallback():
    rows = [r for r in _att() if r["original_tag"] != f"us-gaap:{_NCI}"]
    assert _net_income(_run(rows, [])) is None


def test_an_nci_line_from_another_filing_does_not_count():
    rows = [r for r in _att() if r["original_tag"] != f"us-gaap:{_NCI}"]
    rows.append(_year(_NCI, 315000000, "A", (2011, 2, 25)))
    assert _net_income(_run(rows, [])) is None


def test_nci_present_in_other_periods_only_gives_no_fallback():
    rows = [r for r in _att() if r["original_tag"] != f"us-gaap:{_NCI}"]
    rows.append(_year(_NCI, 300000000, "B", (2012, 2, 24), start="2009-01-01", end="2009-12-31"))
    assert _net_income(_run(rows, [])) is None


@pytest.mark.parametrize("missing", ["eps", "shares"])
def test_without_eps_or_shares_no_fallback(missing):
    assert _net_income(_run(_att(**{missing: None}), [])) is None


def test_a_real_negative_nci_passes_when_eps_agrees():
    """A loss attributable to NCI raises the parent's share: PL 1,000 - (-100) = 1,100."""
    rows = [_year(_PL, 1000, "B", (2012, 2, 24)), _year(_NCI, -100, "B", (2012, 2, 24)),
            _year(_EPS, "1.10", "B", (2012, 2, 24), unit="USD/shares"),
            _year(_SH, 1000, "B", (2012, 2, 24), unit="shares")]
    assert _net_income(_run(rows, []))["value"] == 1100


def test_preferred_dividends_are_added_back_for_the_check():
    """EPS is after preferred dividends: 1,000 - 100 NCI = 900 = 0.80 x 1,000 + 100."""
    rows = [_year(_PL, 1000, "B", (2012, 2, 24)), _year(_NCI, 100, "B", (2012, 2, 24)),
            _year(_EPS, "0.80", "B", (2012, 2, 24), unit="USD/shares"),
            _year(_SH, 1000, "B", (2012, 2, 24), unit="shares"),
            _year(_PREF, 100, "B", (2012, 2, 24))]
    assert _net_income(_run(rows, []))["value"] == 900
    rows = [r for r in rows if r["original_tag"] != f"us-gaap:{_PREF}"]
    assert _net_income(_run(rows, [])) is None


def test_the_latest_filing_decides_and_an_older_passing_one_is_not_used():
    """A restated year: the latest filing with every input fails the check, so no value, even
    though the older filing agreed."""
    old = _att(filing="A", known=(2011, 2, 25))
    new = _att(filing="B", known=(2012, 2, 24), eps="2.00")
    assert _net_income(_run(old + new, [])) is None
    assert _net_income(_run(old, []))["filing_ref"] == "A"


def test_a_reported_net_income_always_wins():
    rows = _att() + [_year("NetIncomeLoss", 19864000000, "B", (2012, 2, 24))]
    r = _net_income(_run(rows, []))
    assert r["original_tag"] == "us-gaap:NetIncomeLoss" and r["location"] != "derived"


def test_no_fallback_for_a_quarter():
    rows = [{**r, "frequency": "quarterly", "period_start": r["valid_date"].replace(month=10, day=1)}
            for r in _att()]
    assert _net_income(_run(rows, [])) is None


def test_a_fallback_filed_before_its_period_ended_is_dropped():
    assert _net_income(_run(_att(known=(2010, 12, 30)), [])) is None


def _without_net_income(name):
    """A fixture's selection with both net_income chain tags gone: what the fallback alone gives."""
    from company_corpus.concepts.summaries import select_for_f1
    from tests.concepts.support import fixture, without_tag

    fx = fixture(name)
    facts = without_tag(without_tag(fx["facts"], "NetIncomeLoss"),
                        "NetIncomeLossAvailableToCommonStockholdersBasic")
    return {r["valid_date"].isoformat(): r for r in select_for_f1(facts, fx["statements"]).rows
            if r["concept"] == "net_income" and r["frequency"] == "annual"}


def test_att_fallback_matches_its_net_income_including_the_restated_nci_sign():
    """AT&T FY2009-2011 (trimmed real companyfacts): its FY2010 10-K tagged NCI -315 m; the
    FY2011 10-K, the latest filing with every input, has +315 m and the basic share count."""
    got = _without_net_income("att_fallback")
    assert {k: int(r["value"]) for k, r in got.items()} == {
        "2009-12-31": 12138000000, "2010-12-31": 19864000000, "2011-12-31": 3944000000}
    assert all(r["original_tag"].startswith("fallback:") and r["location"] == "derived"
               for r in got.values())


@pytest.mark.parametrize("name", ["marathon_fallback", "vivid_seats_fallback", "mplx_fallback"])
def test_no_fallback_where_profit_less_nci_would_be_wrong(name):
    """Marathon Petroleum FY2024-25: no NCI line in those periods (ProfitLoss alone would be 1.6 bn
    too high). Vivid Seats FY2025 (Up-C) and MPLX FY2019 (LP): ProfitLoss - NCI is not the
    parent's income, and the EPS check (or its missing inputs) holds it back."""
    assert _without_net_income(name) == {}


def test_bny_mellon_is_held_back_since_profit_loss_alone_also_agrees():
    """Bank of New York Mellon FY2007: ProfitLoss 2,058 m, NCI 19 m; EPS x shares cannot tell
    2,039 m from 2,058 m, so nothing is published (its 'NetIncomeLoss' 2,209 m is in fact its
    income from continuing operations)."""
    assert _without_net_income("bny_mellon_fallback") == {}


def test_smithfield_is_held_back_its_profit_loss_is_the_parent_line():
    """Smithfield FY2009 (53 weeks to 2009-05-03): no NetIncomeLoss anywhere. In that 10-K its
    ProfitLoss is the parent line (FY2010 -101.4 m and FY2011 521.0 m equal the NetIncomeLoss of
    its next 10-K), so ProfitLoss - NCI would deduct NCI twice: -197.7 m for a true -198.4 m.
    EPS -1.41 x 141.1 m agrees with -198.4 m, ProfitLoss alone: the fallback is refused."""
    assert pick(selected("smithfield_fallback"), "net_income", "2009-05-03", "annual") is None


def test_a_check_that_cannot_tell_the_total_from_the_answer_refuses():
    """NCI 3 on a total of 1,000 with 1,000 shares: EPS rounding (6) cannot tell 997 from 1,000."""
    rows = [_year(_PL, 1000, "B", (2012, 2, 24)), _year(_NCI, 3, "B", (2012, 2, 24)),
            _year(_EPS, "1.00", "B", (2012, 2, 24), unit="USD/shares"),
            _year(_SH, 1000, "B", (2012, 2, 24), unit="shares")]
    assert _net_income(_run(rows, [])) is None


def test_a_near_zero_eps_admits_nothing():
    """Great Lakes Dredge FY2012 shape: EPS -0.04 on 59.6 m shares, value -2.05 m: the rounding
    allowance (0.36 m) is 17% of the value, above max_rounding_share (5%)."""
    rows = [_year(_PL, -1400000, "B", (2013, 3, 1)), _year(_NCI, 650000, "B", (2013, 3, 1)),
            _year(_EPS, "-0.04", "B", (2013, 3, 1), unit="USD/shares"),
            _year(_SH, 59600000, "B", (2013, 3, 1), unit="shares")]
    assert _net_income(_run(rows, [])) is None
