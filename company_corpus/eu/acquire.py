"""Orchestrator for the European acquisition (Pillar A).

resolve universe -> dispatch each entity to its country OAM backend + the
filings.xbrl.org complement -> merge/dedupe -> download every file -> write entity
index, manifests, and the coverage report.
"""
from __future__ import annotations

import json
import logging

from ..config import Config
from ..storage import ShrinkGuardError, Storage
from .dispatcher import merge_documents
from .documents import Document
from .download import download_document
from .entities import Entity, resolve_entities
from .reconcile import reconcile
from .sources.filings_org import FilingsXbrlOrg
from .sources.oam_be import StoriBE
from .sources.oam_ch import DisclosureCH
from .sources.oam_de import BundesanzeigerDE
from .sources.oam_dk import OamDK
from .sources.oam_es import CnmvES
from .sources.oam_euronext import EURONEXT_MICS, EuronextSource, _LISTING_MIC
from .sources.oam_fi import OamFI
from .sources.oam_fr import InfoFinanciereFR
from .sources.oam_gb import NsmGB
from .sources.oam_it import OneInfoIT
from .sources.oam_nl import AfmNL
from .sources.oam_se import OamSE
from .sources.oam_no import NewsWebNO

log = logging.getLogger(__name__)

# Increment A+B+C backends. Entities whose country has no backend resolve but discover
# 0 docs -> the coverage report flags them as "no-documents" (deliberate: never
# silently partial).
COUNTRY_BACKENDS = {
    "BE": StoriBE,
    "CH": DisclosureCH,
    "DE": BundesanzeigerDE,
    "DK": OamDK,
    "ES": CnmvES,
    "FI": OamFI,
    "FR": InfoFinanciereFR,
    "GB": NsmGB,
    # Ireland: the FCA NSM is the de-facto OAM for Irish issuers (verified live —
    # it holds even small Euronext-Growth-Dublin names by LEI), and the Euronext
    # Dublin per-issuer feed is empty. So Irish issuers resolve through the same
    # LEI-keyed NSM backend.
    # Caveats (tracked, not silent): (1) this is a UK mechanism serving an EU
    # jurisdiction — an Irish-only issuer that never passported into the NSM would
    # have no national EU backend and surface as no-documents in reconcile (never
    # a silent gap); the Euronext Dublin market feed remains a future fallback.
    # (2) Give each LEI a single entity in the universe: a dual-listed issuer
    # present as both a GB and an IE entity would yield the same NSM docs under
    # two country labels (first-wins dedup keeps one, order-dependent).
    "IE": NsmGB,
    "IT": OneInfoIT,
    "NL": AfmNL,
    "SE": OamSE,
    "NO": NewsWebNO,
}


def _has_oslo_notice(per_backend) -> bool:
    """True if the Euronext listing probe returned an Oslo (``OSL_``) notice for
    the entity — i.e. it is confirmed admitted to Oslo Børs. The notice number is
    exchange-prefixed (``OSL_…``/``AMS_…``/``LIS_…``), so this is an exchange
    signal, not a name guess."""
    return any(
        d.source == "euronext"
        and str(d.native_meta.get("notice_number", "")).upper().startswith("OSL")
        for docs in per_backend for d in docs
    )


def _backend_name(backend) -> str:
    """The backend's ``name`` tag (the key the run report resolves to an
    authority code); a nameless test double reports under its class name."""
    return getattr(backend, "name", None) or type(backend).__name__


def acquire(specs, *, fetcher, config: Config, download: bool = True,
            write: bool = True) -> dict:
    """Resolve ``specs``, discover every document per backend, download when
    asked, and reconcile coverage.

    ``download=False`` is discovery only (no file, no manifest). ``write=False``
    is a dry run: on top of not downloading, neither the entity index nor the
    coverage file is written and ``coverage_path`` is ``None`` — the CLI's
    default posture. ``download=True`` with ``write=False`` is contradictory
    (downloaded files ARE writes) and raises.

    The summary carries, besides the totals, ``sources``: per backend ``name``,
    the entities it was asked about, the kept documents it contributed
    (``Document.source``), the errors it raised or recorded, ``not_indexed``
    (the entities it answered "not indexed here" for — a note, not an error)
    and ``truncated`` (it recorded a listing that hit a page cap) — the run
    report is fed one row per authority from it. With ``download``, a document
    whose EVERY file failed to download is not an acquired document: it is
    dropped from the kept documents and counters (``documents_failed`` counts
    it, its manifest is discarded) and the entity's coverage row becomes a
    ``source-error`` — a listing with unreachable files is not useful work. So does
    any error a backend raised or recorded, even next to documents: the listing is
    known to be short. Every error item is tagged with the
    backend's ``source`` (a raised discovery goes under the backend that died,
    a download failure under the document's source) so the trail names the
    authority, never a generic orchestrator. ``unresolved`` counts the specs
    that resolved to no LEI (they reach no backend; the coverage file lists them
    as ``unresolved-entity``) and ``unresolved_specs`` lists them — the input
    specs themselves, in input order — so a partially unresolved run can show
    which inputs went nowhere even when nothing is written (dry run).
    """
    if download and not write:
        raise ValueError("download=True requires write=True (downloads are writes)")
    # One issuer is acquired once: two specs resolving to the same LEI (e.g. two
    # share-class ISINs) would otherwise process every doc_id twice. Unresolved
    # entities are kept as they are (each is its own gap); ``entity_specs`` keeps
    # the input spec of every kept entity, for the unresolved listing.
    entities, entity_specs, seen_leis = [], [], set()
    for i, e in enumerate(resolve_entities(specs, fetcher=fetcher)):
        if e.lei:
            if e.lei in seen_leis:
                continue
            seen_leis.add(e.lei)
        entities.append(e)
        entity_specs.append(specs[i] if i < len(specs) else None)
    if write:
        _write_entity_index(entities, config)

    all_docs, errors = [], []
    sources: dict[str, dict] = {}

    def _src(name: str) -> dict:
        return sources.setdefault(
            name, {"entities": 0, "documents": 0, "errors": 0, "not_indexed": 0,
                   "truncated": False})

    def _discover(backend, e) -> list:
        name = _backend_name(backend)
        stats = _src(name)
        stats["entities"] += 1
        try:
            docs = backend.discover(e)
        except Exception as exc:  # noqa: BLE001
            docs = []
            errors.append({"source": name, "context": "discover",
                           "entity": e.lei, "error": str(exc)})
            stats["errors"] += 1
            discover_failures[e.lei] = str(exc)
            log.warning("%s discovery failed for %s: %s", type(backend).__name__, e.lei, exc)
        recorded = list(getattr(backend, "errors", []))
        errors.extend(recorded)
        stats["errors"] += len(recorded)
        if recorded:
            first = recorded[0]  # the row carries one message, the trail has them all
            discover_failures.setdefault(
                e.lei, f"{name}: {first.get('context')}: {first.get('error')}")
        # Every backend records a listing that hit its page cap as an error whose
        # context ends with "truncated" (oam_ch: "six-truncated"/"eqs-truncated").
        # Lift it onto the row so the run report degrades a partial listing
        # even when the backend also returned documents.
        if any(str(x.get("context") or "").endswith("truncated")
               for x in recorded if isinstance(x, dict)):
            stats["truncated"] = True
        # A backend's notes are observations, not failures: "not indexed here"
        # (the aggregator's 404) is counted on its row and never degrades a run.
        notes = getattr(backend, "notes", [])
        stats["not_indexed"] += sum(1 for n in notes if n.get("context") == "not-indexed")
        for n in notes:
            log.info("%s note for %s: %s: %s", name, e.lei, n.get("context"), n.get("note"))
        return docs

    unresolved = 0
    unresolved_specs: list[dict] = []
    # LEI -> the first failure of its discovery, raised by a backend or recorded by
    # one that went on (the national backends record every failure and never raise: a
    # dead call, a listing cut short, an issuer not found in the source's list). It
    # turns the entity's coverage row into a `source-error` instead of a look-alike
    # `no-documents`, or a `none` over a listing known to be short.
    discover_failures: dict[str, str] = {}

    def _collision_sink(e):
        """The per-entity error sink :func:`merge_documents` reports into.

        Two different documents computing one ``doc_id`` would share one raw
        directory and one manifest path, so one of them cannot be acquired at
        all. That is a failure of this entity's discovery, not a dedup: it is
        recorded against the losing backend AND lands in ``discover_failures``,
        which turns the entity's coverage row into a ``source-error`` instead of
        a shorter, healthy-looking listing. The run itself continues -- one
        colliding issuer must not cost the others their work (same doctrine as
        the F1 ``IdentityCollisionError`` in ``pipeline.run``).
        """
        def _sink(kept: Document, dropped: Document) -> None:
            msg = (f"doc_id {kept.doc_id} is computed by two different documents "
                   f"({kept.source}/{kept.native_id} and "
                   f"{dropped.source}/{dropped.native_id}); the second cannot be "
                   "acquired -- one doc_id is one directory")
            errors.append({"source": dropped.source, "context": "identity-collision",
                           "entity": e.lei, "doc_id": kept.doc_id, "error": msg})
            _src(dropped.source)["errors"] += 1
            discover_failures.setdefault(e.lei, msg)
            log.error("identity collision for %s: %s", e.lei, msg)
        return _sink

    for i, e in enumerate(entities):
        if not e.lei:
            unresolved += 1
            # resolve_entities yields one Entity per spec, in order; the fallback
            # only guards a resolver stub that returns a different shape.
            unresolved_specs.append(entity_specs[i] if entity_specs[i] is not None
                                    else {"name": e.name, "country": e.country})
            continue
        backends = []
        cls = COUNTRY_BACKENDS.get(e.country)
        if cls:
            backends.append(cls(fetcher=fetcher, config=config))
        backends.append(FilingsXbrlOrg(fetcher=fetcher, config=config))
        # Euronext is a cross-market complement (corporate-event notices). It is
        # listed AFTER the national backend so that on any genuine overlap the
        # more-complete national document wins the first-occurrence dedup.
        if e.country in EURONEXT_MICS:
            backends.append(EuronextSource(fetcher=fetcher, config=config,
                                           complement=cls is not None))
        elif COUNTRY_BACKENDS.get(e.country) is None:
            # The home country has no backend, but the issuer may be LISTED on a
            # Euronext venue (e.g. a Bermuda/Luxembourg issuer on Oslo/Amsterdam).
            # The notices feed is ISIN-keyed, so query by the entity's ISINs and
            # verify the issuer name per notice (rejects market-wide noise).
            backends.append(EuronextSource(fetcher=fetcher, config=config,
                                           force_mic=_LISTING_MIC))
        per_backend = [_discover(b, e) for b in backends]
        # Corroborated rich Oslo coverage: when the Euronext probe returned an
        # Oslo (OSL_) notice for a non-Norwegian issuer, it is confirmed listed on
        # Oslo Børs — so a name match to Oslo NewsWeb is backed by a second,
        # independent Oslo signal and is safe from a coincidental same-name bind
        # (NewsWeb has no ISIN to key on, so name alone would otherwise be a guess).
        if e.country != "NO" and _has_oslo_notice(per_backend):
            per_backend.append(_discover(NewsWebNO(fetcher=fetcher, config=config), e))
        all_docs.extend(merge_documents(per_backend, on_collision=_collision_sink(e)))

    manifests = 0
    download_errors = 0
    documents_failed = 0
    deduped_by_bytes = 0
    kept_docs = all_docs
    if download:
        # Authoritative cross-backend dedup, confirmed by bytes: same company +
        # same publication-day + a byte-identical file = the same disclosure. The
        # file-name merge above cannot see this when backends name the file
        # differently (e.g. a national OAM vs the Euronext complement); the sha256
        # is the ground truth. doc_type is deliberately NOT in the key — two
        # backends routinely classify the same file differently (Euronext "other"
        # vs a national "annual_report"), and identical bytes already prove
        # identity. First occurrence wins (national backend listed first).
        # A document is a duplicate only when EVERY one of its files is already in
        # one kept document: two disclosures sharing one attachment (e.g. common
        # terms) are still two documents.
        kept_docs = []
        kept_bytes: dict[tuple, list] = {}  # (lei, day) -> [(doc_id, {sha256})]
        processed: set[str] = set()
        for d in all_docs:
            if d.doc_id in processed:
                # The same document twice: its directory and manifest are the
                # kept ones, so it is neither re-downloaded nor discarded.
                continue
            processed.add(d.doc_id)
            man = download_document(d, fetcher=fetcher, config=config)
            day = (d.published_ts or "")[:10]
            files = man.get("files", [])
            bad = [f for f in files if "error" in f]
            shas = {f["sha256"] for f in files if f.get("sha256")}
            sig = (d.lei, day)
            # Not when a file failed: the good files alone may be a subset of a kept
            # document while the missing one differs, and the error must be recorded.
            if (day and shas and not bad
                    and any(shas <= kept for _, kept in kept_bytes.get(sig, ()))):
                _discard_download(man, config)
                deduped_by_bytes += 1
                continue
            if shas:
                kept_bytes.setdefault(sig, []).append((d.doc_id, shas))
            for f in bad:
                download_errors += 1
                _src(d.source)["errors"] += 1
                errors.append({"source": d.source, "context": "download",
                               "doc_id": d.doc_id, "file": f.get("name"),
                               "error": f["error"]})
            if files and len(bad) == len(files):
                # Nothing of this document reached the disk: a failure, not an
                # acquired document. Its manifest would only certify the gap.
                documents_failed += 1
                _discard_download(man, config)
                if d.lei:
                    discover_failures.setdefault(
                        d.lei, f"download: {bad[0].get('name')}: {bad[0]['error']}")
                continue
            manifests += 1
            kept_docs.append(d)
    for d in kept_docs:
        _src(d.source)["documents"] += 1

    cov = reconcile(entities, kept_docs, discover_failures)
    cov_path = None
    if write:
        path = config.reports_dir / "eu_coverage.jsonl"
        # Merged and atomic (Rob-I14): the plain, non-atomic ``write_text`` this
        # replaces truncated the file to the entities of the current run, so an
        # incremental acquire over a slice of the universe destroyed the gap
        # evidence for everything outside that slice.
        try:
            Storage(config).write_coverage(path, cov)
            cov_path = path
        except ShrinkGuardError as exc:
            # The last write of the run, after every download. An uncaught
            # refusal turned a completed acquire -- manifests and all -- into a
            # traceback with no summary at all. It is reported like any other
            # error and ``coverage_path`` stays None, because nothing landed.
            errors.append({"source": "storage", "context": "coverage",
                           "error": str(exc)})
            log.error("coverage write refused: %s", exc)

    return {"entities": len(entities), "unresolved": unresolved,
            "unresolved_specs": unresolved_specs,
            "documents": len(kept_docs),
            "manifests": manifests, "deduped_by_bytes": deduped_by_bytes,
            "download_errors": download_errors, "documents_failed": documents_failed,
            "coverage_path": str(cov_path) if cov_path else None, "errors": errors,
            # Same list under the shared key the run-report feeder reads on every
            # pillar (`_feed_from_out`), so acquire needs no special-casing there.
            "error_items": errors,
            "sources": sources}


def _discard_download(manifest: dict, config: Config) -> None:
    """Remove a byte-confirmed duplicate's downloaded files and manifest.

    Best-effort: the duplicate was downloaded only to confirm its bytes, so its
    artefacts are deleted to avoid storing the same disclosure twice. Different
    doc_id => its own directory, so this never touches the kept document.
    """
    lei = manifest.get("lei") or "UNRESOLVED"
    doc_id = manifest.get("doc_id")
    for f in manifest.get("files", []):
        rel = f.get("path")
        if rel:
            try:
                (config.data_dir / rel).unlink(missing_ok=True)
            except OSError:
                pass
    if doc_id:
        try:
            (config.data_dir / "manifest" / lei / f"{doc_id}.json").unlink(missing_ok=True)
        except OSError:
            pass


def _write_entity_index(entities: list[Entity], config: Config) -> None:
    path = config.data_dir / "universe" / "eu_entities.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps({
        "lei": e.lei, "name": e.name, "country": e.country, "isins": list(e.isins),
        "tickers": list(e.tickers), "resolution": e.resolution}) for e in entities))
