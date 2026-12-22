import json
from pathlib import Path

import pytest

from company_corpus.config import Config
from company_corpus.eu.entities import Entity
from company_corpus.eu.financials import build_eu_financials, facts_for_entity
from company_corpus.xbrl import IFRS_CONCEPTS
from company_corpus.financials import summaries_from_flat

FIX = Path(__file__).parent / "fixtures" / "eu"


class FakeFetcher:
    """Routes get_json by URL: the entity filings list vs each report json_url."""
    def __init__(self, filings, reports):
        self._filings = filings        # list of filing attribute dicts
        self._reports = reports        # {json_url_path: report dict}
    def get_json(self, url, **kw):
        if "/api/entities/" in url:
            return {"data": [{"id": a["fxo_id"], "attributes": a} for a in self._filings]}
        path = url.replace("https://filings.xbrl.org", "")
        return self._reports[path]


def _report(concept_val):
    return {"facts": {"f": {"value": concept_val, "dimensions": {
        "concept": "ifrs-full:Revenue", "entity": "x", "unit": "iso4217:EUR",
        "period": "2020-01-01T00:00:00/2021-01-01T00:00:00"}}}}


def test_facts_for_entity_unions_filings():
    filings = [{"fxo_id": "1", "country": "FR", "period_end": "2020-12-31",
                "date_added": "2021-05-01 00:00:00",
                "json_url": "/r/2020.json", "package_url": "/r/2020.zip", "report_url": "/r/2020.html"}]
    fetcher = FakeFetcher(filings, {"/r/2020.json": _report(100)})
    ent = Entity(lei="5493001KJTIIGC8Y1R12", name="X", country="FR")
    flat = facts_for_entity(ent, fetcher=fetcher)
    assert "Revenue" in flat
    assert flat["Revenue"][0]["val"] == 100
    assert flat["Revenue"][0]["filed"] == "2021-05-01"


def test_build_eu_financials_writes_unified_rows(tmp_path, monkeypatch):
    filings = [{"fxo_id": "1", "country": "FR", "period_end": "2020-12-31",
                "date_added": "2021-05-01 00:00:00",
                "json_url": "/r/2020.json", "package_url": "/r/2020.zip", "report_url": "/r/2020.html"}]
    fetcher = FakeFetcher(filings, {"/r/2020.json": _report(100)})
    # resolve_entities hits GLEIF; stub it to a fixed entity for this unit test.
    monkeypatch.setattr("company_corpus.eu.financials.resolve_entities",
                        lambda specs, **kw: [Entity(lei="5493001KJTIIGC8Y1R12", name="X", country="FR")])
    cfg = Config(data_dir=tmp_path)
    rep = build_eu_financials([{"lei": "5493001KJTIIGC8Y1R12"}], fetcher=fetcher, config=cfg, write=True)
    assert rep["entities"] == 1 and rep["with_financials"] == 1 and rep["periods"] == 1
    out = (tmp_path / "financials_eu" / "5493001KJTIIGC8Y1R12.jsonl").read_text().splitlines()
    rows = [json.loads(x) for x in out]
    rev = next(r for r in rows if r["kind"] == "reported" and r["concept"] == "revenue")
    assert rev["value"] == 100 and rev["lei"] == "5493001KJTIIGC8Y1R12" and rev["currency"] == "EUR"
    # Canonical RowBase (ARCH-C1): EU issuer id is the LEI (entity_id, id_scheme
    # "lei"), country from GLEIF, source "esef", form = the ESEF doc_type.
    assert rev["entity_id"] == "5493001KJTIIGC8Y1R12" and rev["id_scheme"] == "lei"
    assert rev["country"] == "FR" and rev["source"] == "esef"
    assert rev["form"] == "annual_report" and rev["is_financial"] is None
    assert rev["publication_date"] == "2021-05-01"
    assert (tmp_path / "reports" / "eu_financials_coverage.jsonl").exists()


def test_build_eu_financials_no_lei_records_coverage(tmp_path, monkeypatch):
    # An unresolved entity (no LEI) must be recorded in coverage, never dropped.
    monkeypatch.setattr("company_corpus.eu.financials.resolve_entities",
                        lambda specs, **kw: [Entity(lei=None, name="Unknown", country="FR")])
    cfg = Config(data_dir=tmp_path)
    rep = build_eu_financials([{"name": "Unknown"}], fetcher=FakeFetcher([], {}), config=cfg)
    assert rep["entities"] == 1 and rep["no_financials"] == 1 and rep["with_financials"] == 0
    cov = [json.loads(x) for x in
           (tmp_path / "reports" / "eu_financials_coverage.jsonl").read_text().splitlines()]
    assert cov[0]["status"] == "unresolved" and cov[0]["lei"] is None


def test_build_eu_financials_no_filings_records_coverage(tmp_path, monkeypatch):
    # An entity with a LEI but no indexed filings -> no-financials, still recorded.
    monkeypatch.setattr("company_corpus.eu.financials.resolve_entities",
                        lambda specs, **kw: [Entity(lei="9845006BFDJF0375E466", name="NoFilings", country="FR")])
    cfg = Config(data_dir=tmp_path)
    rep = build_eu_financials([{"lei": "9845006BFDJF0375E466"}], fetcher=FakeFetcher([], {}), config=cfg)
    assert rep["entities"] == 1 and rep["no_financials"] == 1 and rep["with_financials"] == 0
    cov = [json.loads(x) for x in
           (tmp_path / "reports" / "eu_financials_coverage.jsonl").read_text().splitlines()]
    assert cov[0]["status"] == "no-financials" and cov[0]["lei"] == "9845006BFDJF0375E466"


def test_build_eu_financials_refuses_a_malformed_lei_and_keeps_going(tmp_path, monkeypatch):
    """A malformed LEI costs its own issuer, not the run (DI-I7).

    ``normalize_lei`` raises on a resolver-supplied id that is not an ISO 17442
    shape, and nothing used to catch it: the writer's ValueError aborted the
    whole batch. Now the issuer is recorded ``invalid-identifier`` with one
    timestamped error item and the loop continues -- the next issuer's table is
    still written.
    """
    filings = [{"fxo_id": "1", "country": "FR", "period_end": "2020-12-31",
                "date_added": "2021-05-01 00:00:00",
                "json_url": "/r/2020.json", "package_url": "/r/2020.zip", "report_url": "/r/2020.html"}]
    fetcher = FakeFetcher(filings, {"/r/2020.json": _report(100)})
    monkeypatch.setattr("company_corpus.eu.financials.resolve_entities",
                        lambda specs, **kw: [
                            Entity(lei="LEI1", name="Malformed", country="FR"),
                            Entity(lei="5493001KJTIIGC8Y1R12", name="X", country="FR")])
    cfg = Config(data_dir=tmp_path)
    rep = build_eu_financials([{"lei": "LEI1"}, {"lei": "5493001KJTIIGC8Y1R12"}],
                              fetcher=fetcher, config=cfg, write=True)
    assert rep["entities"] == 2
    assert rep["errors"] == 1 and len(rep["error_items"]) == 1
    item = rep["error_items"][0]
    assert item["entity_id"] == "LEI1" and item["source"] == "esef" and item["ts"]
    # An invalid identifier is neither "no financials" nor "unresolved".
    assert rep["no_financials"] == 0 and rep["unresolved"] == 0
    cov = [json.loads(x) for x in
           (tmp_path / "reports" / "eu_financials_coverage.jsonl").read_text().splitlines()]
    bad = next(c for c in cov if c["lei"] == "LEI1")
    assert bad["status"] == "invalid-identifier" and bad["error"]
    # The loop continued: the well-formed issuer still got its table.
    assert rep["with_financials"] == 1
    assert (tmp_path / "financials_eu" / "5493001KJTIIGC8Y1R12.jsonl").exists()
    assert [p.name for p in (tmp_path / "financials_eu").glob("*.jsonl")] == \
        ["5493001KJTIIGC8Y1R12.jsonl"]


def test_real_esef_fsecure_end_to_end(tmp_path, monkeypatch):
    # REAL-value guard on the whole IFRS chain (facts_for_entity ->
    # summaries_from_flat -> compute_derived -> build_eu_financials), using a genuine
    # filings.xbrl.org filing: F-Secure Oyj FY2022, LEI 9845006BFDJF0375E466 (see the
    # fixture's _provenance block: fxo_id, source URL + sha256). All figures are
    # verbatim EUR from that report; a silent mapping regression would fail here.
    report = json.loads((FIX / "fsecure_esef_2022.json").read_text())
    lei = "9845006BFDJF0375E466"
    json_path = "/9845006BFDJF0375E466/2022-12-31/ESEF/FI/1/9845006BFDJF0375E466-2022-12-31-fi.json"
    filings = [{"fxo_id": f"{lei}-2022-12-31-ESEF-FI-1", "country": "FI",
                "period_end": "2022-12-31", "date_added": "2023-02-21 10:33:44.055676",
                "json_url": json_path, "report_url": json_path.replace(".json", ".html")}]

    class _Fetcher:
        def get_json(self, url, **kw):
            if "/api/entities/" in url:
                return {"data": [{"id": a["fxo_id"], "attributes": a} for a in filings]}
            if url.endswith(json_path):
                return report
            raise RuntimeError(url)

    fetcher = _Fetcher()
    ent = Entity(lei=lei, name="F-Secure Oyj", country="FI")

    # 1) facts_for_entity: real OIM facts, EUR, carrying the filing's publication date.
    flat = facts_for_entity(ent, fetcher=fetcher)
    assert flat["Revenue"][0]["val"] == 111017000
    assert flat["Revenue"][0]["unit"] == "EUR"
    assert flat["Revenue"][0]["filed"] == "2023-02-21"

    # 2) summaries_from_flat + 3) compute_derived (sector_known=False, exactly as the
    #    EU pillar drives it). Revenue + equity reported; derived to the cent.
    s = summaries_from_flat(flat, concepts=IFRS_CONCEPTS, company="F-Secure Oyj",
                            company_current="F-Secure Oyj", sic=None, sector_known=False)
    fy = next(x for x in s if x.frequency == "annual" and x.fy == 2022)
    assert fy.values["revenue"]["value"] == 111017000
    assert fy.values["equity"]["value"] == 24804000
    assert fy.values["equity"]["tag"] == "EquityAttributableToOwnersOfParent"
    d = fy.derived
    assert d["working_capital"]["value"] == 20577000            # 47,828,000 - 27,251,000, exact
    assert d["operating_margin"]["value"] == pytest.approx(38770000 / 111017000 * 100)
    assert d["roe"]["value"] == pytest.approx(30153000 / 24804000 * 100)  # no NCI -> not gated (E-I3)
    assert d["current_ratio"]["sector_relevant"] is None        # sector unknown -> not asserted (E-I4)

    # 4) build_eu_financials end-to-end -> unified rows on disk.
    monkeypatch.setattr("company_corpus.eu.financials.resolve_entities",
                        lambda specs, **kw: [ent])
    cfg = Config(data_dir=tmp_path)
    rep = build_eu_financials([{"lei": lei}], fetcher=fetcher, config=cfg, write=True)
    assert rep["with_financials"] == 1 and rep["periods"] >= 1
    rows = [json.loads(x) for x in
            (tmp_path / "financials_eu" / f"{lei}.jsonl").read_text().splitlines()]
    rev = next(r for r in rows if r["kind"] == "reported" and r["concept"] == "revenue")
    eqr = next(r for r in rows if r["kind"] == "reported" and r["concept"] == "equity")
    wc = next(r for r in rows if r["kind"] == "derived" and r["concept"] == "working_capital")
    assert rev["value"] == 111017000 and rev["currency"] == "EUR" and rev["is_financial"] is None
    assert eqr["value"] == 24804000
    assert wc["value"] == 20577000                              # derived monetary, to the cent


def _carlsberg_rows(tmp_path, monkeypatch, report):
    """The rows written for Carlsberg A/S from one report: {(period_end, concept): value}."""
    lei = "5299001O0WJQYB5GYZ19"
    path = f"/{lei}/2024-12-31/ESEF/DK/0/Carlsberg-2024-12-31-en.json"
    filings = [{"fxo_id": f"{lei}-2024-12-31-ESEF-DK-0", "country": "DK", "period_end": "2024-12-31",
                "date_added": "2025-03-18 17:37:08.861303", "json_url": path}]
    monkeypatch.setattr("company_corpus.eu.financials.resolve_entities",
                        lambda specs, **kw: [Entity(lei=lei, name="CARLSBERG A/S", country="DK")])
    rep = build_eu_financials([{"lei": lei}], fetcher=FakeFetcher(filings, {path: report}),
                              config=Config(data_dir=tmp_path), write=True)
    assert rep["with_financials"] == 1 and rep["errors"] == 0
    rows = map(json.loads, (tmp_path / "financials_eu" / f"{lei}.jsonl").read_text().splitlines())
    return {(r["period_end"], r["concept"]): r["value"] for r in rows if r["kind"] != "derived_ttm"}


def test_real_esef_carlsberg_shows_its_debt(tmp_path, monkeypatch):
    """Carlsberg files 27.4bn of long-term and 10.7bn of short-term borrowings (DKK): the output
    had no debt at all, because the pack's debt tags do not exist in the taxonomy."""
    rows = _carlsberg_rows(tmp_path, monkeypatch,
                           json.loads((FIX / "carlsberg_esef_2024.json").read_text()))
    fy24 = {c: v for (end, c), v in rows.items() if end == "2024-12-31"}
    assert fy24["long_term_debt"] == 27_392_000_000
    assert fy24["short_term_debt"] == 10_748_000_000
    assert fy24["payables"] == 23_317_000_000
    assert fy24["total_debt"] == 38_140_000_000
    assert fy24["net_debt"] == 38_140_000_000 - 11_542_000_000
    assert fy24["debt_to_equity"] == pytest.approx(38_140 / 27_771)
    assert rows["2023-12-31", "total_debt"] == 30_763_000_000 + 8_338_000_000


def test_build_eu_financials_dry_run_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr("company_corpus.eu.financials.resolve_entities",
                        lambda specs, **kw: [Entity(lei="5493001KJTIIGC8Y1R12", name="X", country="FR")])
    filings = [{"fxo_id": "1", "country": "FR", "period_end": "2020-12-31",
                "date_added": "2021-05-01 00:00:00",
                "json_url": "/r/2020.json", "package_url": "/r/2020.zip", "report_url": "/r/2020.html"}]
    fetcher = FakeFetcher(filings, {"/r/2020.json": _report(100)})
    cfg = Config(data_dir=tmp_path)
    rep = build_eu_financials([{"lei": "5493001KJTIIGC8Y1R12"}], fetcher=fetcher, config=cfg, write=False)
    assert rep["with_financials"] == 1 and rep["coverage_path"] is None
    assert not (tmp_path / "financials_eu").exists()
    assert not (tmp_path / "reports").exists()


def _dk_esef_xml(facts: dict) -> bytes:
    """A Virk ESEF instance: FY2024 revenue and the balance-sheet ``facts``, in DKK."""
    lines = "".join(f'<ifrs-full:{tag} contextRef="i" unitRef="u" decimals="0">{val}</ifrs-full:{tag}>'
                    for tag, val in facts.items())
    entity = ('<xbrli:entity><xbrli:identifier scheme="http://standards.iso.org/iso/17442">'
              '5299001O0WJQYB5GYZ19</xbrli:identifier></xbrli:entity>')
    return f"""<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
 xmlns:ifrs-full="https://xbrl.ifrs.org/taxonomy/2022-03-24/ifrs-full"
 xmlns:iso4217="http://www.xbrl.org/2003/iso4217">
<xbrli:context id="i">{entity}<xbrli:period><xbrli:instant>2024-12-31</xbrli:instant></xbrli:period></xbrli:context>
<xbrli:context id="d">{entity}<xbrli:period><xbrli:startDate>2024-01-01</xbrli:startDate>
<xbrli:endDate>2024-12-31</xbrli:endDate></xbrli:period></xbrli:context>
<xbrli:unit id="u"><xbrli:measure>iso4217:DKK</xbrli:measure></xbrli:unit>
<ifrs-full:Revenue contextRef="d" unitRef="u" decimals="0">5000</ifrs-full:Revenue>{lines}
</xbrli:xbrl>""".encode()


_FROM_DEBT = {"total_debt", "net_debt", "net_cash", "debt_to_equity", "debt_to_assets", "invested_capital"}


@pytest.mark.parametrize("lines,total_debt", [
    ({"LongtermBorrowings": 700, "ShorttermBorrowings": 300}, 1000),
    # The current part, or some of it, is filed under a tag the pack does not read: no total.
    ({"LongtermBorrowings": 700, "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings": 400}, None),
    ({"LongtermBorrowings": 700, "ShorttermBorrowings": 300, "CurrentPortionOfLongtermBorrowings": 100}, None),
    # ``Borrowings`` includes it: the total is whole.
    ({"Borrowings": 1100, "LongtermBorrowings": 700,
      "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings": 400}, 1100),
])
def test_no_total_debt_when_a_current_line_is_not_read(tmp_path, monkeypatch, lines, total_debt):
    from company_corpus.registers.concepts_dk import map_dk_esef

    lines = {**lines, "Assets": 5000, "Equity": 2000, "Liabilities": 3000, "CashAndCashEquivalents": 50}

    def fact(tag, value, period):
        return {"value": str(value), "dimensions": {"concept": f"ifrs-full:{tag}", "entity": "x",
                                                    "unit": "iso4217:DKK", "period": period}}

    report = {"facts": {tag: fact(tag, val, "2025-01-01T00:00:00") for tag, val in lines.items()}}
    report["facts"]["r"] = fact("Revenue", 5000, "2024-01-01T00:00:00/2025-01-01T00:00:00")
    esef = {concept: v for (_, concept), v in _carlsberg_rows(tmp_path, monkeypatch, report).items()}
    (summary,) = map_dk_esef(_dk_esef_xml(lines))
    danish = {concept: v["value"] for concept, v in summary.derived.items()}
    for derived in (esef, danish):
        assert derived.get("total_debt") == total_debt
        assert _FROM_DEBT & set(derived) == (_FROM_DEBT if total_debt else set())
    assert esef["assets"] == 5000


def test_an_older_filing_with_an_unread_line_does_not_hide_a_newer_whole_one():
    """Per filing: FY2023 as re-filed a year later, with both lines, is whole."""
    from company_corpus.xbrl import drop_partial_debt

    def point(val, accn):
        return {"val": val, "end": "2023-12-31", "unit": "DKK", "accn": accn}

    flat = {"LongtermBorrowings": [point(700, "fy23"), point(700, "fy24")],
            "ShorttermBorrowings": [point(400, "fy24")],
            "CurrentPortionOfLongtermBorrowings": [point(400, "fy23")]}
    kept = drop_partial_debt(flat)
    assert [p["accn"] for p in kept["LongtermBorrowings"]] == ["fy24"]
    assert kept["ShorttermBorrowings"] == flat["ShorttermBorrowings"]
