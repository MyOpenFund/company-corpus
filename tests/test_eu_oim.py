import json
from pathlib import Path

import pytest

from company_corpus.xbrl import normalize_unit, normalize_period, flatten_oim_json

FIX = Path(__file__).parent / "fixtures" / "eu"


def test_normalize_unit():
    assert normalize_unit("iso4217:EUR") == "EUR"
    assert normalize_unit("iso4217:GBP/xbrli:shares") == "GBP/shares"
    assert normalize_unit("xbrli:shares") == "shares"
    assert normalize_unit("xbrli:pure") is None
    assert normalize_unit(None) is None


def test_normalize_period_canonical_midnight_shift():
    # A Dec-2020 year-end balance instant is canonically "2021-01-01T00:00:00".
    start, end, instant = normalize_period("2021-01-01T00:00:00")
    assert instant is True and start is None and end.isoformat() == "2020-12-31"
    # The matching FY2020 duration ends on the same midnight -> same conventional end.
    s, e, inst = normalize_period("2020-01-01T00:00:00/2021-01-01T00:00:00")
    assert inst is False and s.isoformat() == "2020-01-01" and e.isoformat() == "2020-12-31"


def test_flatten_drops_dimensioned_and_normalizes():
    report = {"facts": {
        "f1": {"value": 100, "dimensions": {
            "concept": "ifrs-full:Revenue", "entity": "x", "unit": "iso4217:EUR",
            "period": "2020-01-01T00:00:00/2021-01-01T00:00:00"}},
        "f2": {"value": 500, "dimensions": {
            "concept": "ifrs-full:Assets", "entity": "x", "unit": "iso4217:EUR",
            "period": "2021-01-01T00:00:00"}},
        "f3": {"value": 7, "dimensions": {   # dimensioned breakdown -> MUST be dropped
            "concept": "ifrs-full:Equity", "entity": "x", "unit": "iso4217:EUR",
            "period": "2021-01-01T00:00:00",
            "ifrs-full:ComponentsOfEquityAxis": "ifrs-full:IssuedCapitalMember"}},
    }}
    flat = flatten_oim_json(report, filed="2023-04-01", form="annual_report", accn="fxo-1")
    assert set(flat) == {"Revenue", "Assets"}            # f3 dropped
    rev = flat["Revenue"][0]
    assert rev["val"] == 100 and rev["unit"] == "EUR"
    assert rev["start"] == "2020-01-01" and rev["end"] == "2020-12-31"
    assert rev["filed"] == "2023-04-01" and rev["form"] == "annual_report" and rev["tag"] == "Revenue"
    assert "start" not in flat["Assets"][0] and flat["Assets"][0]["end"] == "2020-12-31"


def test_flatten_coerces_string_values_to_numbers():
    report = {"facts": {
        "rev": {"value": "16297000000", "dimensions": {
            "concept": "ifrs-full:Revenue", "entity": "x", "unit": "iso4217:EUR",
            "period": "2020-01-01T00:00:00/2021-01-01T00:00:00"}},
        "eps": {"value": "0.85", "dimensions": {
            "concept": "ifrs-full:BasicEarningsLossPerShare", "entity": "x",
            "unit": "iso4217:EUR/xbrli:shares",
            "period": "2020-01-01T00:00:00/2021-01-01T00:00:00"}},
    }}
    flat = flatten_oim_json(report, filed="2023-04-01", form="annual_report", accn="fxo-1")
    rev = flat["Revenue"][0]["val"]
    assert rev == 16297000000 and isinstance(rev, int)
    eps = flat["BasicEarningsLossPerShare"][0]["val"]
    assert eps == 0.85 and isinstance(eps, float)


# ---------------------------------------------------------------------------
# Only the IFRS taxonomy's own facts: an issuer's tag may carry the same local name
# ---------------------------------------------------------------------------

_FLATTEN = {"filed": "2025-03-18", "form": "annual_report", "accn": "fxo-1"}
_IFRS_NS = "https://xbrl.ifrs.org/taxonomy/2022-03-24/ifrs-full"


def _report(namespaces, *facts):
    """A report declaring ``namespaces`` with one EUR FY2024 fact per (concept, value)."""
    return {"documentInfo": {"namespaces": namespaces} if namespaces else {}, "facts": {
        f"f{i}": {"value": str(value), "dimensions": {
            "concept": concept, "entity": "x", "unit": "iso4217:EUR",
            "period": "2024-01-01T00:00:00/2025-01-01T00:00:00"}}
        for i, (concept, value) in enumerate(facts)}}


def test_flatten_leaves_out_the_issuers_own_tags():
    """The real Carlsberg report declares its own namespace (CAR) next to ifrs-full."""
    report = json.loads((FIX / "carlsberg_esef_2024.json").read_text())
    own = {f["dimensions"]["concept"] for f in report["facts"].values()
           if f["dimensions"]["concept"].startswith("CAR:")}
    assert own == {"CAR:SpecialItemsIncomeExpense", "CAR:CurrentDepositsOnReturnablePackagingMaterials"}
    flat = flatten_oim_json(report, **_FLATTEN)
    assert not {c.split(":")[1] for c in own} & set(flat)
    assert [p["val"] for p in flat["Revenue"]] == [75_011_000_000.0, 73_585_000_000.0]


@pytest.mark.parametrize("facts", [
    [("CAR:Revenue", 750), ("ifrs-full:Revenue", 10_000)],
    [("ifrs-full:Revenue", 10_000), ("CAR:Revenue", 750)],
])
def test_an_issuers_tag_never_replaces_the_ifrs_figure(facts):
    ns = {"CAR": "http://xbrl.carlsberggroup.com/2024-12-31", "ifrs-full": _IFRS_NS}
    flat = flatten_oim_json(_report(ns, *facts), **_FLATTEN)
    assert [p["val"] for p in flat["Revenue"]] == [10_000]
    # Alone, it is not the IFRS figure either.
    assert flatten_oim_json(_report(ns, ("CAR:Equity", 1)), **_FLATTEN) == {}


def test_the_declared_namespace_decides_not_the_prefix():
    ns = {"ifrs": _IFRS_NS, "ifrs-full": "http://acme.example/2024"}
    flat = flatten_oim_json(_report(ns, ("ifrs-full:Revenue", 750), ("ifrs:Revenue", 10_000)), **_FLATTEN)
    assert [p["val"] for p in flat["Revenue"]] == [10_000]


def test_without_a_declaration_the_usual_prefix_decides():
    flat = flatten_oim_json(_report(None, ("acme:Revenue", 750), ("ifrs-full:Revenue", 10_000)), **_FLATTEN)
    assert [p["val"] for p in flat["Revenue"]] == [10_000]


def test_ifrs_only_false_keeps_every_taxonomy():
    """The UK accounts carry the FRC taxonomies, whose tags ``map_ch_facts`` picks itself."""
    report = _report({"core": "http://xbrl.frc.org.uk/fr/2025-01-01/core"}, ("core:TurnoverRevenue", 5))
    assert set(flatten_oim_json(report, ifrs_only=False, **_FLATTEN)) == {"TurnoverRevenue"}
    assert flatten_oim_json(report, **_FLATTEN) == {}
