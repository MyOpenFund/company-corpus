import copy
import json
from importlib import resources

import pytest

from company_corpus.concepts.dictionary import (
    DEFAULT_TABLES,
    DictionaryError,
    load_dictionary,
    parse_dictionary,
)

REVIEWED_NEW = {"long_term_debt_lines", "long_term_debt_incl_current", "payables_and_accrued",
                "receivables_total", "debt_total", "debt_components", "debt_current_total",
                "net_income_consolidated", "interest_net", "cash_and_st_investments"}


def _read(path: str) -> dict:
    return json.loads(resources.files("company_corpus.concepts").joinpath(path)
                      .read_text(encoding="utf-8"))


def _raw() -> tuple[dict, list[tuple[str, dict]]]:
    return _read("concepts.json"), [("us_gaap", _read("tags/us_gaap.json"))]


def _second_table() -> dict:
    return {"taxonomy": "ifrs-full", "namespace": "ifrs-full", "position_version_prefix": "ifrs/",
            "concepts": {"assets": {"status": "reviewed", "on_several": "first",
                                    "tags": ["Assets"], "statement_only_tags": []}}}


def test_the_packaged_dictionary_has_the_decided_shape():
    d = load_dictionary(("us_gaap",))
    assert d.version == "3.1.0" and d.conflict_tolerance == 0.01 and d.restatement_tolerance == 0.5
    assert len(d.concepts) == 71 and d.namespaces == ("us-gaap",)
    us = d.table("us-gaap")
    assert us.position_version_prefix == "us-gaap/" and len(us.entries) == 71
    reviewed = {k for k, e in us.entries.items() if e.status == "reviewed"}
    assert len(reviewed) == 48 and REVIEWED_NEW <= reviewed
    assert [k for k, e in us.entries.items() if e.on_several == "sum"] == [
        "long_term_debt_lines", "debt_components"]
    assert [k for k, e in us.entries.items() if e.rank == "chain_first"] == ["sga_expense"]
    assert us.entries["debt_components"].tags[-3:] == (
        "us-gaap:ConvertibleDebt", "us-gaap:LineOfCredit", "us-gaap:OtherBorrowings")
    assert us.entries["liabilities"].computed.total_tag == "us-gaap:LiabilitiesAndStockholdersEquity"
    assert "dei:EntityCommonStockSharesOutstanding" in us.entries["shares_outstanding"].tags
    assert d.concepts["eps_basic"].kind == "money/shares" and d.concepts["cash"].kind == "money"


def test_every_tag_has_one_spec_keyed_by_full_tag_and_helpers_are_included():
    specs = load_dictionary(("us_gaap",)).tag_specs()
    assert specs["dei:EntityCommonStockSharesOutstanding"].ns == "dei"
    assert specs["dei:EntityCommonStockSharesOutstanding"].taxonomy_ns == "us-gaap"
    assert specs["us-gaap:EarningsPerShareBasic"].kind == "money/shares"
    assert specs["us-gaap:LiabilitiesAndStockholdersEquity"].instant is True
    assert specs["us-gaap:TemporaryEquityCarryingAmount"].kind == "money"
    assert specs["us-gaap:Assets"].full == "us-gaap:Assets"


def test_the_same_bare_tag_in_two_namespaces_is_two_specs():
    concepts, tables = _raw()
    d = parse_dictionary(concepts, [*tables, ("ifrs_full", _second_table())])
    specs = d.tag_specs()
    assert specs["us-gaap:Assets"].taxonomy_ns == "us-gaap"
    assert specs["ifrs-full:Assets"].taxonomy_ns == "ifrs-full"
    assert [t.namespace for t, _ in d.entries("assets")] == ["us-gaap", "ifrs-full"]
    assert d.entries("goodwill")[0][0].namespace == "us-gaap" and len(d.entries("goodwill")) == 1


def test_default_tables_are_loaded_by_default():
    assert load_dictionary().namespaces == tuple(
        load_dictionary(DEFAULT_TABLES).namespaces)


def test_the_ifrs_table_is_loaded_by_default_and_follows_the_rules():
    d = load_dictionary()
    assert d.namespaces == ("us-gaap", "ifrs-full")
    ifrs = d.table("ifrs-full")
    assert ifrs.position_version_prefix == "ifrs/" and ifrs.entries
    assert all(e.computed is None for e in ifrs.entries.values())
    assert all(t.startswith("ifrs-full:") for e in ifrs.entries.values() for t in e.all_tags)


@pytest.mark.parametrize("change, message", [
    (lambda c, t: c["concepts"]["cash"].update(statement="XX"), "unknown statement"),
    (lambda c, t: c["concepts"]["cash"].update(kind="USD"), "kind"),
    (lambda c, t: c["concepts"]["cash"].update(instant="yes"), "instant"),
    (lambda c, t: c.update(version="one"), "version"),
    (lambda c, t: c.update(conflict_tolerance=-1), "conflict_tolerance"),
    (lambda c, t: c.update(restatement_tolerance="x"), "restatement_tolerance"),
    (lambda c, t: t["concepts"]["cash"].update(on_several="avg"), "on_several"),
    (lambda c, t: t["concepts"]["cash"].update(status="maybe"), "status"),
    (lambda c, t: t["concepts"]["cash"].update(rank="tag_first"), "rank 'tag_first' is invalid"),
    (lambda c, t: t["concepts"]["debt_components"].update(rank="chain_first"),
     "debt_components: rank chain_first needs on_several first"),
    (lambda c, t: t["concepts"]["cash"].update(tags=[], statement_only_tags=[]), "no tags"),
    (lambda c, t: t["concepts"]["goodwill"]["tags"].append("Assets"), "already in"),
    (lambda c, t: t["concepts"]["goodwill"]["tags"].append("ifrs-full:Goodwill"), "namespace"),
    (lambda c, t: t["concepts"].update(nope=t["concepts"]["cash"]), "unknown concept"),
    (lambda c, t: t["concepts"]["liabilities"]["computed"]["minus_first_of"].append("nope"),
     "unknown concept"),
    (lambda c, t: t.update(namespace=""), "namespace"),
    (lambda c, t: t.update(position_version_prefix=""), "position_version_prefix"),
])
def test_a_bad_dictionary_is_refused(change, message):
    concepts, tables = copy.deepcopy(_raw())
    change(concepts, tables[0][1])
    with pytest.raises(DictionaryError, match=message):
        parse_dictionary(concepts, tables)


@pytest.mark.parametrize("change, message", [
    (lambda t: t["concepts"]["assets"].update(tags=["us-gaap:Assets"]), "already in"),
    (lambda t: t.update(namespace="us-gaap"), "namespace us-gaap"),
    (lambda t: t.update(position_version_prefix="us-gaap/"), "position_version_prefix"),
])
def test_two_tables_must_not_overlap(change, message):
    concepts, tables = copy.deepcopy(_raw())
    second = _second_table()
    change(second)
    with pytest.raises(DictionaryError, match=message):
        parse_dictionary(concepts, [*tables, ("ifrs_full", second)])


def test_an_error_names_the_table():
    concepts, tables = copy.deepcopy(_raw())
    tables[0][1]["concepts"]["cash"]["status"] = "maybe"
    with pytest.raises(DictionaryError, match=r"us_gaap: cash"):
        parse_dictionary(concepts, tables)


def test_load_dictionary_rejects_a_bare_string():
    with pytest.raises(TypeError, match="not a string"):
        load_dictionary("us_gaap")


def test_only_declared_dividends_keep_a_fact_filed_before_its_period_ended():
    d = load_dictionary()
    assert d.version == "3.1.0"
    keep = {k for k, c in d.concepts.items() if c.filed_before_period_end == "keep"}
    assert keep == {"dividends_per_share"}
    assert d.concepts["short_term_debt"].filed_before_period_end == "drop"
    assert d.concepts["preferred_dividends"].filed_before_period_end == "drop"


def test_the_top_level_rule_is_required():
    concepts, tables = _raw()
    del concepts["filed_before_period_end"]
    with pytest.raises(DictionaryError, match="filed_before_period_end"):
        parse_dictionary(concepts, tables)


@pytest.mark.parametrize("value", ["maybe", None, ["drop"]])
@pytest.mark.parametrize("where", ["top", "concept"])
def test_an_unknown_rule_is_refused(where, value):
    concepts, tables = _raw()
    if where == "top":
        concepts["filed_before_period_end"] = value
    else:
        concepts["concepts"]["revenue"]["filed_before_period_end"] = value
    with pytest.raises(DictionaryError, match="filed_before_period_end"):
        parse_dictionary(concepts, tables)


def test_an_unknown_concept_key_is_refused():
    """A misspelt rule must not silently fall back to the top-level default."""
    concepts, tables = _raw()
    concepts["concepts"]["revenue"]["filed_before_period_ends"] = "keep"
    with pytest.raises(DictionaryError, match="revenue: unknown key.*filed_before_period_ends"):
        parse_dictionary(concepts, tables)


def test_a_concept_overrides_the_top_level_rule():
    concepts, tables = _raw()
    concepts["filed_before_period_end"] = "keep"
    concepts["concepts"]["revenue"]["filed_before_period_end"] = "drop"
    d = parse_dictionary(concepts, tables)
    assert d.concepts["revenue"].filed_before_period_end == "drop"
    assert d.concepts["assets"].filed_before_period_end == "keep"


def test_the_rule_on_a_tag_table_entry_is_refused():
    """The rule is a concept's meaning, so it lives in concepts.json, never in a tag table."""
    concepts, tables = _raw()
    tables[0][1]["concepts"]["revenue"]["filed_before_period_end"] = "keep"
    with pytest.raises(DictionaryError, match="us_gaap: revenue: unknown key.*filed_before_period_end"):
        parse_dictionary(concepts, tables)


@pytest.mark.parametrize("where", ["concepts.json", "us_gaap"])
def test_a_stray_top_level_key_is_refused(where):
    concepts, tables = _raw()
    (concepts if where == "concepts.json" else tables[0][1])["conflict_tolerence"] = 0.02
    with pytest.raises(DictionaryError, match=f"{where}: unknown key.*conflict_tolerence"):
        parse_dictionary(concepts, tables)


# TASK-63: a tag broader than its concept answers only as a fallback, and every value it gives is
# flagged ``broad_definition`` (Marc, 2026-12-27, the IFRS combined capex line).
@pytest.mark.parametrize("broad, message", [
    (["PaymentsForCapitalImprovements"], None),
    (["PaymentsToAcquirePropertyPlantAndEquipment"], "first tag"),
    (["us-gaap:Revenues"], "not in its chain"),
    ("PaymentsForCapitalImprovements", "list"),
])
def test_broad_tags_are_later_tags_of_the_entry_chain(broad, message):
    concepts, tables = copy.deepcopy(_raw())
    tables[0][1]["concepts"]["capex"]["broad_tags"] = broad
    if message is None:
        e = parse_dictionary(concepts, tables).table("us-gaap").entries["capex"]
        assert e.broad_tags == ("us-gaap:PaymentsForCapitalImprovements",)
    else:
        with pytest.raises(DictionaryError, match=rf"us_gaap: capex: .*{message}"):
            parse_dictionary(concepts, tables)


def test_broad_tags_need_a_first_entry():
    concepts, tables = copy.deepcopy(_raw())
    entry = tables[0][1]["concepts"]["debt_components"]
    entry["broad_tags"] = [entry["tags"][1]]
    with pytest.raises(DictionaryError, match="debt_components: broad_tags need on_several first"):
        parse_dictionary(concepts, tables)


def test_an_entry_without_broad_tags_has_none():
    assert load_dictionary().table("us-gaap").entries["capex"].broad_tags == ()


def test_a_broad_tag_listed_twice_is_refused():
    concepts, tables = copy.deepcopy(_raw())
    tables[0][1]["concepts"]["capex"]["broad_tags"] = ["PaymentsForCapitalImprovements"] * 2
    with pytest.raises(DictionaryError, match="capex: broad tag .* listed twice"):
        parse_dictionary(concepts, tables)


def test_a_computed_total_cannot_read_a_concept_with_broad_tags():
    """A computed total subtracts its base concept's picked value and is never flagged broad,
    so its base must not have broad tags in the same table."""
    concepts, tables = copy.deepcopy(_raw())
    equity = tables[0][1]["concepts"]["equity_total"]
    equity["broad_tags"] = [equity["tags"][1]]
    with pytest.raises(DictionaryError, match="liabilities: computed reads equity_total"):
        parse_dictionary(concepts, tables)
