import json
import sys
import pytest
from dataclasses import replace
from datetime import date
from company_corpus.config import Config
from company_corpus.eu import acquire as acq
from company_corpus.eu.documents import Document
from company_corpus.eu.entities import Entity


def test_acquire_resolves_dispatches_merges_and_reconciles(monkeypatch, tmp_path):
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    ent = Entity("L1", "SAP SE", "DE", resolution="lei")
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [ent])

    class _Backend:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e):
            return [Document("de-1", "L1", "DE", "annual_report", date(2023, 12, 31),
                             None, "x", "de", "oam-de", [{"name": "r", "sha256": "h"}], {})]
    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _Backend})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _Backend)

    summary = acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg, download=False)
    assert summary["entities"] == 1
    assert summary["documents"] == 1  # both backends return the same doc -> deduped to 1
    assert (cfg.data_dir / "reports" / "eu_coverage.jsonl").exists()


def test_euronext_appended_after_national_for_its_markets(monkeypatch, tmp_path):
    """For a Euronext market, acquire runs the national backend BEFORE Euronext
    (so the national doc wins dedup ties) — asserted behaviorally, not by grep."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    ent = Entity("L1", "ASML", "NL", resolution="lei")  # NL has a national backend
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [ent])

    calls = []

    def _mk(tag):
        class _B:
            def __init__(self, *a, **k): self.errors = []
            def discover(self, e): calls.append(tag); return []
        return _B

    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"NL": _mk("national")})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _mk("filings"))
    monkeypatch.setattr(acq, "EuronextSource", _mk("euronext"))

    acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg, download=False)
    assert "euronext" in calls, "Euronext must be invoked for an NL (XAMS) entity"
    assert calls.index("national") < calls.index("euronext"), "national must run first"


def test_has_oslo_notice_signal():
    from company_corpus.eu.acquire import _has_oslo_notice
    osl = Document("e1", "L", "CY", "other", None, "x", "x", "en", "euronext", [],
                   {"notice_number": "OSL_20260101_1_EUR"})
    ams = Document("e2", "L", "NL", "other", None, "x", "x", "en", "euronext", [],
                   {"notice_number": "AMS_20260101_1_EUR"})
    assert _has_oslo_notice([[osl]]) is True
    assert _has_oslo_notice([[ams]]) is False
    assert _has_oslo_notice([[]]) is False


def test_oslo_corroboration_invokes_newsweb_only_when_listed(monkeypatch, tmp_path):
    """A non-NO uncovered issuer gets the rich Oslo NewsWeb pass ONLY when the
    Euronext probe returned an Oslo (OSL_) notice — corroboration, no name guess."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    ent = Entity("L1", "Frontline plc", "CY", resolution="isin")  # CY: no backend
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [ent])
    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {})

    class _Noop:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return []
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _Noop)

    osl_doc = Document("euronext-1", "L1", "CY", "other", None, "2026-01-01", "x",
                       "en", "euronext", [], {"notice_number": "OSL_20260101_1_EUR"})
    called = {}

    class _NewsWeb:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): called["name"] = e.name; return []
    monkeypatch.setattr(acq, "NewsWebNO", _NewsWeb)

    # 1. Euronext returns an Oslo notice -> NewsWeb invoked.
    class _EurOslo:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return [osl_doc]
    monkeypatch.setattr(acq, "EuronextSource", _EurOslo)
    acq.acquire([{"isin": "X"}], fetcher=object(), config=cfg, download=False)
    assert called.get("name") == "Frontline plc"

    # 2. Euronext returns a non-Oslo (Amsterdam) notice -> NewsWeb NOT invoked.
    called.clear()
    ams_doc = Document("euronext-2", "L1", "CY", "other", None, "2026-01-01", "x",
                       "en", "euronext", [], {"notice_number": "AMS_20260101_1_EUR"})

    class _EurAms:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return [ams_doc]
    monkeypatch.setattr(acq, "EuronextSource", _EurAms)
    acq.acquire([{"isin": "X"}], fetcher=object(), config=cfg, download=False)
    assert "name" not in called


def test_uncovered_country_gets_euronext_listing_fallback(monkeypatch, tmp_path):
    """An entity whose home country has no backend (e.g. Bermuda) gets the
    Euronext listing fallback (force_mic set), so a venue-listed offshore issuer
    is still covered."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    ent = Entity("L1", "2020 Bulkers Ltd", "BM", resolution="isin")  # BM: no backend
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [ent])
    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {})  # nothing for BM

    class _Noop:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return []
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _Noop)

    captured = {}

    class _Euronext:
        def __init__(self, *a, force_mic=None, **k):
            captured["force_mic"] = force_mic
            self.errors = []
        def discover(self, e): return []
    monkeypatch.setattr(acq, "EuronextSource", _Euronext)

    acq.acquire([{"isin": "BMG9156K1018"}], fetcher=object(), config=cfg, download=False)
    assert captured.get("force_mic") == acq._LISTING_MIC  # listing mode engaged


def test_acquire_dedupes_byte_identical_across_backends(monkeypatch, tmp_path):
    """Two backends emit the same disclosure (same lei/day/type) under different
    file names; once downloaded, the identical sha256 confirms the duplicate and
    the second (lower-priority) copy is dropped from the corpus."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    ent = Entity("L1", "EDP", "PT", resolution="lei")
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [ent])

    # Same content, different file names + doc_type -> survives the file-name merge.
    nat = Document("nat-1", "L1", "PT", "annual_report", None, "2026-04-23", "x", "en",
                   "oam-pt", [{"name": "afm.pdf", "url": "u1", "kind": "document"}], {})
    eur = Document("eur-9", "L1", "PT", "other", None, "2026-04-23", "x", "en",
                   "euronext", [{"name": "euronext-9.pdf", "url": "u2", "kind": "document"}], {})

    class _NatBackend:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return [nat]

    class _EurBackend:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return [eur]

    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"PT": _NatBackend})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _EurBackend)

    # Both files download to the SAME bytes (identical sha256).
    def _fake_download(doc, *, fetcher, config):
        f = doc.files[0]
        return {"doc_id": doc.doc_id, "lei": doc.lei,
                "files": [{"name": f["name"], "sha256": "IDENTICAL",
                           "path": f"raw/{doc.doc_id}/{f['name']}"}]}
    monkeypatch.setattr(acq, "download_document", _fake_download)

    summary = acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg, download=True)
    assert summary["deduped_by_bytes"] == 1
    assert summary["documents"] == 1        # only the first (national) doc kept
    assert summary["manifests"] == 1


def test_acquire_surfaces_download_errors(monkeypatch, tmp_path):
    """acquire() must record per-file download failures in summary['errors']
    and expose them via download_errors count — never silently drop them."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    ent = Entity("L2", "Test Corp", "FR", resolution="lei")
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [ent])

    doc = Document(
        "fr-bad", "L2", "FR", "annual_report", date(2023, 12, 31),
        None, "x", "fr", "oam-fr",
        [{"name": "bad.pdf", "url": "https://example.com/bad.pdf", "kind": "document"}],
        {}
    )

    class _DiscoverBackend:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return [doc]

    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"FR": _DiscoverBackend})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _DiscoverBackend)

    # Fake fetcher whose download always raises
    class _FailFetcher:
        def download(self, url, dest): raise RuntimeError("network unreachable")

    # Monkeypatch download_document to simulate a file-level error in the manifest
    def _fake_download(doc, *, fetcher, config):
        return {
            "doc_id": doc.doc_id,
            "files": [{"name": "bad.pdf", "url": "https://example.com/bad.pdf",
                       "error": "network unreachable"}],
        }

    monkeypatch.setattr(acq, "download_document", _fake_download)

    summary = acq.acquire([{"lei": "L2"}], fetcher=_FailFetcher(), config=cfg, download=True)

    assert summary["download_errors"] >= 1
    assert any(e.get("context") == "download" for e in summary["errors"])


def _noop_backend(name=None):
    class _B:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return []
    if name:
        _B.name = name
    return _B


def test_acquire_write_false_writes_nothing(monkeypatch, tmp_path):
    """The CLI's dry run: discovery only, no entity index, no coverage file."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    ent = Entity("L1", "SAP SE", "DE", resolution="lei")
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [ent])
    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _noop_backend()})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _noop_backend())

    summary = acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg,
                          download=False, write=False)
    assert summary["coverage_path"] is None
    assert not (cfg.data_dir / "reports" / "eu_coverage.jsonl").exists()
    assert not (cfg.data_dir / "universe" / "eu_entities.jsonl").exists()


def test_acquire_download_requires_write(monkeypatch, tmp_path):
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [])
    with pytest.raises(ValueError):
        acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg, download=True, write=False)


def test_acquire_reports_per_backend_counts(monkeypatch, tmp_path):
    """`sources` says, per backend name, how many entities it was asked about,
    how many kept documents it contributed and how many errors it raised or
    recorded — the run report's per-authority rows come from here. A discover
    failure is tagged with the backend's name, never a generic 'acquire'."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    ents = [Entity("L1", "SAP SE", "DE", resolution="lei"),
            Entity("L2", "Siemens", "DE", resolution="lei"),
            Entity(None, "ghost", "", resolution="unresolved")]
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: ents)

    class _National:
        name = "oam-de"
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e):
            if e.lei == "L2":
                raise RuntimeError("Bundesanzeiger down")
            self.errors.append({"source": self.name, "context": "list", "url": "u",
                                "error": "404"})
            return [Document("de-1", "L1", "DE", "annual_report", date(2023, 12, 31),
                             None, "x", "de", "oam-de", [{"name": "r", "sha256": "h"}], {})]

    class _Filings:
        name = "filings.xbrl.org"
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e):
            return [Document(f"f-{e.lei}", e.lei, "DE", "annual_report", date(2022, 12, 31),
                             None, "x", "en", "filings.xbrl.org",
                             [{"name": "q", "sha256": "k"}], {})]

    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _National})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _Filings)

    summary = acq.acquire([{"lei": "L1"}, {"lei": "L2"}, {"isin": "X"}],
                          fetcher=object(), config=cfg, download=False, write=False)
    assert summary["entities"] == 3 and summary["unresolved"] == 1
    # The input specs that resolved to no LEI, in input order (one Entity per spec).
    assert summary["unresolved_specs"] == [{"isin": "X"}]
    assert summary["sources"] == {
        "oam-de": {"entities": 2, "documents": 1, "errors": 2, "not_indexed": 0,
                   "truncated": False},
        "filings.xbrl.org": {"entities": 2, "documents": 2, "errors": 0, "not_indexed": 0,
                             "truncated": False},
    }
    dead = [e for e in summary["errors"] if e.get("context") == "discover"]
    assert dead == [{"source": "oam-de", "context": "discover", "entity": "L2",
                     "error": "Bundesanzeiger down"}]
    assert len(summary["errors"]) == 2


def test_acquire_counts_aggregator_not_indexed_as_a_note(monkeypatch, tmp_path):
    """A filings.xbrl.org 404 (issuer not indexed) is a note on the backend's
    row, not an error: `not_indexed` counts it, `errors` stays 0."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    monkeypatch.setattr(acq, "resolve_entities",
                        lambda specs, *, fetcher: [Entity("L1", "X", "DE", resolution="lei")])

    class _Empty:
        name = "oam-de"
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return []

    class _NotIndexed:
        name = "filings.xbrl.org"
        def __init__(self, *a, **k):
            self.errors = []
            self.notes = []
        def discover(self, e):
            self.notes.append({"source": self.name, "context": "not-indexed", "url": "u",
                               "note": "HTTP 404"})
            return []

    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _Empty})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _NotIndexed)
    summary = acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg,
                          download=False, write=False)
    assert summary["errors"] == []
    assert summary["sources"]["filings.xbrl.org"]["not_indexed"] == 1
    assert summary["sources"]["filings.xbrl.org"]["errors"] == 0
    assert summary["sources"]["oam-de"]["not_indexed"] == 0


@pytest.mark.parametrize("context", ["truncated", "six-truncated", "eqs-truncated"])
def test_acquire_propagates_backend_truncation(monkeypatch, tmp_path, context):
    """A backend that records a truncation (its error `context` ends with
    'truncated') marks its own row `truncated` — even though it returned
    documents — so the run report can degrade a partial listing."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    monkeypatch.setattr(acq, "resolve_entities",
                        lambda specs, *, fetcher: [Entity("L1", "X", "DE", resolution="lei")])

    class _Partial:
        name = "oam-de"
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e):
            self.errors.append({"source": self.name, "context": context, "url": "u",
                                "error": "hit the page cap; more may exist"})
            return [Document("de-1", "L1", "DE", "annual_report", date(2023, 12, 31),
                             None, "x", "de", "oam-de", [{"name": "r", "sha256": "h"}], {})]

    class _Clean:
        name = "filings.xbrl.org"
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e):
            self.errors.append({"source": self.name, "context": "discover", "url": "u",
                                "error": "boom"})
            return []

    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _Partial})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _Clean)
    summary = acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg,
                          download=False, write=False)
    assert summary["documents"] == 1
    assert summary["sources"]["oam-de"]["truncated"] is True
    assert summary["sources"]["filings.xbrl.org"]["truncated"] is False


class _ForbiddenFetcher:
    """Every download is refused (403): the listing is fine, the files are not."""

    def download(self, url, dest):
        raise RuntimeError(f"403 Forbidden for {url}")


def _one_doc_backend(name="oam-de"):
    class _B:
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e):
            return [Document("de-1", "L1", "DE", "annual_report", date(2023, 12, 31),
                             "2024-04-01", "x", "de", "oam-de",
                             [{"name": "r.pdf", "url": "https://x/r.pdf", "kind": "pdf"}], {})]
    _B.name = name
    return _B


class _NoDocs:
    name = "filings.xbrl.org"
    def __init__(self, *a, **k): self.errors = []
    def discover(self, e): return []


def test_acquire_document_with_every_file_failed_is_not_useful_work(monkeypatch, tmp_path):
    """A document whose every file failed to download is a failure, not an
    acquired document: not counted in `documents` / `manifests` / the backend's
    `documents`, no manifest left on disk, and the entity's coverage row says
    `source-error` (the OAM listed it; the files could not be fetched)."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    monkeypatch.setattr(acq, "resolve_entities",
                        lambda specs, *, fetcher: [Entity("L1", "X", "DE", resolution="lei")])
    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _one_doc_backend()})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _NoDocs)

    summary = acq.acquire([{"lei": "L1"}], fetcher=_ForbiddenFetcher(), config=cfg,
                          download=True, write=True)
    assert summary["documents"] == 0 and summary["manifests"] == 0
    assert summary["download_errors"] == 1 and summary["documents_failed"] == 1
    assert summary["sources"]["oam-de"] == {
        "entities": 1, "documents": 0, "errors": 1, "not_indexed": 0, "truncated": False}
    assert [e["context"] for e in summary["errors"]] == ["download"]
    assert not list((cfg.data_dir / "manifest").rglob("*.json"))
    cov = [json.loads(x) for x in
           (cfg.data_dir / "reports" / "eu_coverage.jsonl").read_text().splitlines() if x]
    assert cov[0]["gap"] == "source-error" and "403" in cov[0]["error"]


def test_a_doc_id_collision_degrades_the_entity_instead_of_deduping_it(monkeypatch, tmp_path):
    """Two backends handing back different documents that compute one doc_id
    would share one raw directory and one manifest. The run keeps going (the
    other entities are fine) but the entity is a ``source-error``, never a
    silently-shorter listing."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    ent = Entity("L1", "SAP SE", "DE", resolution="lei")
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [ent])

    def _mk(url):
        class _B:
            name = "oam-de"

            def __init__(self, *a, **k):
                self.errors = []

            def discover(self, e):
                return [Document("dup", "L1", "DE", "other", None, "2024-01-01", "x",
                                 "de", "oam-de", [{"url": url}], {})]
        return _B

    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _mk("https://a.invalid/1.pdf")})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _mk("https://b.invalid/2.pdf"))

    summary = acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg, download=False)
    assert any(x.get("context") == "identity-collision" for x in summary["errors"]), \
        summary["errors"]
    rows = [json.loads(line) for line in
            (cfg.data_dir / "reports" / "eu_coverage.jsonl").read_text().splitlines()]
    assert [r["gap"] for r in rows] == ["source-error"]


# ---------------------------------------------------------------------------
# Byte dedup: never discard the kept document itself; a shared attachment alone
# does not make two documents the same disclosure.
# ---------------------------------------------------------------------------

def _disk_download(doc, *, fetcher, config):
    """Fake ``download_document``: writes each file and the manifest to disk; a
    file's sha256 is taken from its ``sha`` key (identical bytes = identical sha)."""
    files = []
    for f in doc.files:
        rel = f"raw/{doc.lei}/{doc.doc_id}/{f['name']}"
        (config.data_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (config.data_dir / rel).write_text(f["sha"])
        files.append({"name": f["name"], "sha256": f["sha"], "path": rel})
    man = {"doc_id": doc.doc_id, "lei": doc.lei, "files": files}
    mpath = config.data_dir / "manifest" / doc.lei / f"{doc.doc_id}.json"
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(man))
    return man


def _docs_backend(docs):
    class _B:
        name = "oam-de"
        def __init__(self, *a, **k): self.errors = []
        def discover(self, e): return list(docs)
    return _B


def _doc(native_id, *files):
    return Document(native_id, "L1", "DE", "other", None, "2026-04-23", "x", "en", "oam-de",
                    [{"name": n, "url": f"u/{native_id}/{n}", "kind": "document", "sha": s}
                     for n, s in files], {})


def test_two_specs_resolving_to_one_lei_keep_the_document_on_disk(monkeypatch, tmp_path):
    """Two share-class ISINs of one issuer resolve to the same LEI. The same doc_id
    was processed twice and the second pass, finding its own bytes, deleted the
    kept document's files and manifest while the summary still said documents=1."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [
        Entity("L1", "X", "DE", resolution="isin"), Entity("L1", "X", "DE", resolution="isin")])
    doc = _doc("de-1", ("report.pdf", "S1"))
    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _docs_backend([doc])})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _NoDocs)
    monkeypatch.setattr(acq, "download_document", _disk_download)

    summary = acq.acquire([{"isin": "DE0000000001"}, {"isin": "DE0000000002"}],
                          fetcher=object(), config=cfg, download=True)
    assert summary["entities"] == 1
    assert summary["documents"] == 1 and summary["manifests"] == 1
    assert summary["deduped_by_bytes"] == 0
    assert (cfg.data_dir / "manifest" / "L1" / f"{doc.doc_id}.json").exists()
    assert (cfg.data_dir / f"raw/L1/{doc.doc_id}/report.pdf").exists()


def test_a_shared_attachment_alone_does_not_discard_a_document(monkeypatch, tmp_path):
    """Two disclosures sharing one attachment are two documents; only a document
    whose every file is already in a kept document is a byte duplicate."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    monkeypatch.setattr(acq, "resolve_entities",
                        lambda specs, *, fetcher: [Entity("L1", "X", "DE", resolution="lei")])
    a = _doc("de-a", ("a.pdf", "A"), ("terms.pdf", "SHARED"))
    b = _doc("de-b", ("b.pdf", "B"), ("terms.pdf", "SHARED"))
    c = _doc("de-c", ("copy-of-terms.pdf", "SHARED"))     # subset of a kept doc
    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _docs_backend([a, b, c])})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _NoDocs)
    monkeypatch.setattr(acq, "download_document", _disk_download)

    summary = acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg, download=True)
    assert summary["documents"] == 2 and summary["manifests"] == 2
    assert summary["deduped_by_bytes"] == 1
    for d in (a, b):
        assert (cfg.data_dir / "manifest" / "L1" / f"{d.doc_id}.json").exists()
        assert (cfg.data_dir / f"raw/L1/{d.doc_id}/terms.pdf").exists()
    assert (cfg.data_dir / f"raw/L1/{b.doc_id}/b.pdf").exists()
    assert not (cfg.data_dir / "manifest" / "L1" / f"{c.doc_id}.json").exists()


def test_a_partly_failed_document_is_not_byte_deduped_and_its_error_is_recorded(
        monkeypatch, tmp_path):
    """A document with one file downloaded and one failed: its good file alone is a subset
    of a kept document, but the failed file may well differ, so it is not a duplicate. It
    is kept (its manifest records the gap) and the download error is reported; before, the
    dedup discarded it and the ``continue`` skipped the error accounting."""
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    monkeypatch.setattr(acq, "resolve_entities",
                        lambda specs, *, fetcher: [Entity("L1", "X", "DE", resolution="lei")])
    a = _doc("de-a", ("a.pdf", "A"), ("terms.pdf", "SHARED"))
    c = _doc("de-c", ("terms.pdf", "SHARED"), ("extra.pdf", "NEVER-FETCHED"))

    def _download(doc, *, fetcher, config):
        man = _disk_download(replace(doc, files=[f for f in doc.files
                                                 if f["name"] != "extra.pdf"]),
                             fetcher=fetcher, config=config)
        if any(f["name"] == "extra.pdf" for f in doc.files):
            man["files"].append({"name": "extra.pdf", "error": "HTTP 503"})
        return man

    monkeypatch.setattr(acq, "COUNTRY_BACKENDS", {"DE": _docs_backend([a, c])})
    monkeypatch.setattr(acq, "FilingsXbrlOrg", _NoDocs)
    monkeypatch.setattr(acq, "download_document", _download)

    summary = acq.acquire([{"lei": "L1"}], fetcher=object(), config=cfg, download=True)
    assert summary["deduped_by_bytes"] == 0
    assert summary["documents"] == 2 and summary["manifests"] == 2
    assert summary["download_errors"] == 1 and summary["documents_failed"] == 0
    assert [(e["doc_id"], e["file"], e["error"]) for e in summary["errors"]
            if e.get("context") == "download"] == [(c.doc_id, "extra.pdf", "HTTP 503")]
    assert (cfg.data_dir / "manifest" / "L1" / f"{c.doc_id}.json").exists()
    assert (cfg.data_dir / f"raw/L1/{c.doc_id}/terms.pdf").exists()


# ---------------------------------------------------------------------------
# Errors a backend RECORDS (it never raises) reach the coverage row
# ---------------------------------------------------------------------------

_REAL_LEI = "5493001KJTIIGC8Y1R12"


class _DeadFetcher:
    """The site is down: every call fails."""

    def _fail(self, *a, **k):
        raise ConnectionError("site down")

    get_json = get_text = post_json = post_text = _fail


def _coverage_row(monkeypatch, tmp_path, country, fetcher, *, name="Example Issuer",
                  isins=("XX0000000001",)):
    """Run the REAL backends of ``country`` over ``fetcher``: (summary, coverage row)."""
    monkeypatch.setitem(sys.modules, "curl_cffi", None)  # BE: never its own HTTP client
    ent = Entity(_REAL_LEI, name, country, isins=isins, resolution="lei")
    monkeypatch.setattr(acq, "resolve_entities", lambda specs, *, fetcher: [ent])
    cfg = Config(data_dir=tmp_path / "data", contact="t@e.com")
    summary = acq.acquire([{"lei": _REAL_LEI}], fetcher=fetcher, config=cfg,
                          download=False, write=True)
    (row,) = (cfg.data_dir / "reports" / "eu_coverage.jsonl").read_text().splitlines()
    return summary, json.loads(row)


@pytest.mark.parametrize("country", [*sorted(acq.COUNTRY_BACKENDS), "PT", "LU"])
def test_a_dead_source_is_a_source_error_on_every_real_backend(monkeypatch, tmp_path, country):
    """No real backend raises: each records its failure and returns an empty list. That is a
    dead source, not an issuer that published nothing."""
    summary, row = _coverage_row(monkeypatch, tmp_path, country, _DeadFetcher())
    assert row["doc_count"] == 0
    assert row["gap"] == "source-error"
    first = summary["errors"][0]  # the national source is asked first
    assert row["error"] == f"{first['source']}: {first['context']}: {first['error']}"


def test_a_listing_cut_short_is_a_source_error_next_to_its_documents(monkeypatch, tmp_path):
    """The AMF announces 1,500 records and dies after the first 100: the 100 documents are kept,
    the row does not say "no gap"."""

    class _HalfReadFR:
        def get_json(self, url, **_):
            if "filings.xbrl.org" in url:
                return {"data": []}
            if "offset=0" not in url:
                raise ConnectionError("503 from the OAM")
            return {"total_count": 1500, "results": [
                {"uin_idt_uin": f"U{i}", "url_de_recuperation": f"https://x/{i}.pdf",
                 "subtype_of_information": "Annual financial report",
                 "informationdeposee_inf_dat_emt": "2024-03-01"} for i in range(100)]}

        def get_text(self, url, **_):
            return ""

    summary, row = _coverage_row(monkeypatch, tmp_path, "FR", _HalfReadFR())
    assert summary["documents"] == row["doc_count"] == 100
    assert row["gap"] == "source-error" and "503 from the OAM" in row["error"]


def test_a_german_register_with_only_third_party_rows_is_not_an_error(monkeypatch, tmp_path):
    """The full-text search returns rows of other publishers that mention the issuer. Leaving
    them out is what the filter is for: the source is healthy, the issuer published nothing."""
    from .test_oam_de import _SYNTH_RESULTS, _SynthFetcher

    class _HealthyDE(_SynthFetcher):
        def get_json(self, url, **_):
            return {"data": []}

    only_others = _SYNTH_RESULTS.replace("SAP SE<br/>Walldorf", "Another Fund LP<br/>London")
    summary, row = _coverage_row(monkeypatch, tmp_path, "DE", _HealthyDE(only_others),
                                 name="SAP SE")
    assert row["gap"] == "no-documents" and "error" not in row
    assert summary["errors"] == [] and summary["sources"]["oam-de"]["errors"] == 0


class _FrenchListing:
    """A healthy AMF listing of one document; Euronext must not be called without an ISIN."""

    def get_json(self, url, **_):
        if "filings.xbrl.org" in url:
            return {"data": []}
        return {"total_count": 1, "results": [
            {"uin_idt_uin": "U1", "url_de_recuperation": "https://x/1.pdf",
             "subtype_of_information": "Annual financial report",
             "informationdeposee_inf_dat_emt": "2024-03-01"}]}

    def get_text(self, url, **_):
        raise AssertionError(url)


def test_no_isin_for_the_euronext_complement_is_a_note(monkeypatch, tmp_path, caplog):
    """The French register is asked by LEI and its listing is complete. Euronext, a complement
    keyed on the ISIN, was never asked: it did not fail, now or on any later run."""
    with caplog.at_level("INFO", logger=acq.log.name):
        summary, row = _coverage_row(monkeypatch, tmp_path, "FR", _FrenchListing(), isins=())
    assert row["gap"] == "none" and row["doc_count"] == 1
    assert summary["errors"] == [] and summary["sources"]["euronext"]["errors"] == 0
    assert "euronext note" in caplog.text and "no-isin" in caplog.text


@pytest.mark.parametrize("country", ["PT", "LU"])
def test_no_isin_stays_an_error_where_euronext_is_the_only_market_source(
        monkeypatch, tmp_path, country):
    """No national source: nothing was asked, so "no-documents" would be a guess."""
    _, row = _coverage_row(monkeypatch, tmp_path, country, _FrenchListing(), isins=())
    assert row["gap"] == "source-error" and "euronext: no-isin" in row["error"]
