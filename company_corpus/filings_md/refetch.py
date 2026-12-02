"""Re-download a filing's original documents from EDGAR, checked byte for byte.

``filings-markdown`` keeps only the Markdown: the original HTML is never stored, because EDGAR is
a permanent archive. This module gets it back on purpose (a new conversion, a citation of the exact
source), from the inventory the manifest row carries (``FilingRecord.sources``): every document
fetched for the Markdown has its URL and the sha256 of its bytes. Each download is checked against
that hash; a document whose bytes differ raises :class:`RefetchMismatch` and nothing of it is
written.

A filing from before EDGAR's per-document folders (before ~2001) has no URL per document: its
documents were split from the complete submission ``.txt``. That file is downloaded and checked
against its own hash, then split again exactly as ``filings-markdown`` split it, and each part is
checked against its hash.

Files are written to ``out_dir`` only, never under the corpus data directory: the corpus keeps no
original bytes.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from ..config import Config
from ..http import Fetcher
from ..models import FilingRecord
from ..storage import Storage
from .index import decode_response, sgml_documents

__all__ = ["RefetchMismatch", "find_record", "refetch_sources"]


class RefetchMismatch(ValueError):
    """A re-downloaded document's bytes differ from the hash recorded when it was converted."""

    def __init__(self, name: str, expected: str, got: str):
        self.name, self.expected, self.got = name, expected, got
        super().__init__(f"{name}: sha256 {got} differs from the recorded {expected}; "
                         "nothing of it was written")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def find_record(storage: Storage, doc_id: str, *, cik: str | None = None) -> FilingRecord:
    """The manifest record of ``doc_id``: in ``cik``'s manifest when given, else every manifest
    is searched. ``LookupError`` when no manifest holds it."""
    ciks = [cik] if cik else sorted(p.stem for p in storage.config.manifest_dir.glob("*.jsonl"))
    for c in ciks:
        rec = storage.load_manifest(c).get(doc_id)
        if rec is not None:
            return rec
    raise LookupError(f"no manifest row has doc_id {doc_id!r}")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def refetch_sources(doc_id: str, *, config: Config, fetcher: Fetcher, out_dir: Path,
                    names: list[str] | None = None, cik: str | None = None) -> list[Path]:
    """Download the original documents of ``doc_id`` into ``out_dir`` and return their paths.

    The documents are the ones its Markdown was made from (``kept == "markdown"`` in the
    manifest's ``sources``), or the ones named in ``names`` (any inventoried document with a
    URL, or a part of a split complete submission). Every download is checked against its
    recorded sha256 before it is written (:class:`RefetchMismatch` otherwise).

    ``ValueError`` when ``out_dir`` lies inside the corpus data directory, when the record has
    no inventory (converted before ``filings-markdown`` recorded one), or when a named document
    is not in it; ``LookupError`` when no manifest has ``doc_id``.
    """
    out_dir = Path(out_dir)
    if _inside(out_dir, config.data_dir):
        raise ValueError(f"out_dir {out_dir} is inside the corpus data directory "
                         f"{config.data_dir}: refetched originals are never stored in the corpus")
    rec = find_record(Storage(config), doc_id, cik=cik)
    sources = rec.sources or []
    if not sources:
        raise ValueError(f"{doc_id}: the manifest row has no sources inventory to refetch from")

    if names is None:
        wanted = [s for s in sources if s.get("kept") == "markdown"]
    else:
        unknown = sorted(set(names) - {s.get("name") for s in sources})
        if unknown:
            raise ValueError(f"{doc_id}: not in the inventory: {', '.join(unknown)}")
        wanted = [s for s in sources if s.get("name") in names]

    direct = [s for s in wanted if s.get("url")]
    split = [s for s in wanted if not s.get("url")]
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    for s in direct:
        data = fetcher.get(s["url"]).content
        _check(s, data)
        written.append(_write(out_dir, s["name"], data))

    if split:
        complete = next((s for s in sources if s.get("url") and not s.get("type")
                         and str(s.get("name", "")).lower().endswith(".txt")), None)
        if complete is None or not complete.get("sha256"):
            raise ValueError(f"{doc_id}: the parts {[s['name'] for s in split]} have no URL and "
                             "the inventory has no hashed complete submission to split")
        raw = fetcher.get(complete["url"])
        _check(complete, raw.content)
        text, encoding = decode_response(raw)  # split exactly as filings-markdown did
        parts = {(d.sequence, d.name): body
                 for d, body in sgml_documents(text, accession=rec.accession, encoding=encoding)}
        for s in split:
            body = parts.get((s.get("seq"), s.get("name")))
            if body is None:
                raise ValueError(f"{doc_id}: {s.get('name')} (seq {s.get('seq')}) is not in the "
                                 "complete submission any more")
            _check(s, body)
            written.append(_write(out_dir, s["name"], body))
    return written


def _check(source: dict, data: bytes) -> None:
    expected = source.get("sha256")
    if not expected:
        raise ValueError(f"{source.get('name')}: no recorded sha256 to check the download against")
    got = _sha256(data)
    if got != expected:
        raise RefetchMismatch(str(source.get("name")), expected, got)


def _write(out_dir: Path, name: str, data: bytes) -> Path:
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError(f"refusing to write a document named {name!r}")
    path = out_dir / name
    path.write_bytes(data)
    return path
