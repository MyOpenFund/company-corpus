"""A tiny tokenizer and a tiny dataset with the real schema. Every text is invented."""
from __future__ import annotations

import hashlib
import io
import json
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import requests

from company_corpus.config import Config
from company_corpus.open10k.hub import Hub

GONE, KEPT, OTHER = "0000000101", "0000000202", "0000000303"
ADDED = {300: "<|start|>", 301: "    ", 302: "\n\n\n"}
MERGED = {256: "Item", 257: "the", 258: "Ġof"}


def byte_symbols() -> dict[int, str]:
    """The byte-level alphabet: byte -> the character that writes it in a vocabulary."""
    keep = [*range(33, 127), *range(161, 173), *range(174, 256)]
    out = {b: chr(b) for b in keep}
    out.update({b: chr(256 + n) for n, b in enumerate(b for b in range(256) if b not in out)})
    return out


def tokenizer_json() -> dict:
    vocab = {s: b for b, s in byte_symbols().items()} | {s: i for i, s in MERGED.items()}
    return {"decoder": {"type": "ByteLevel"}, "model": {"type": "BPE", "vocab": vocab},
            "added_tokens": [{"id": i, "content": c} for i, c in ADDED.items()]}


def ids_of(text: str) -> list[int]:
    return list(text.encode("utf-8"))


def ten_k(year: int, words: str = "business") -> str:
    """An invented annual report with Items the splitter finds."""
    body = f"The company describes its {words} in {year}. " * 30
    return "\n\n".join([f"FORM 10-K for {year}", "Item 1. Business", body, "Item 1A. Risk Factors",
                        body, "Item 7. Management's Discussion and Analysis", body,
                        "Item 8. Financial Statements", body]) + "\n"


def doc(accession, cik, form="10-K", day=date(2005, 3, 1), seq=1, type_=None, text=None,
        filename="", ids=None, sha=None, n_tokens=None) -> dict:
    text = ten_k(day.year) if text is None else text
    ids = ids_of(text) if ids is None else ids
    return {"identifier": f"s3://x/{accession}/{seq}.json", "dataset": "edgar",
            "mime_type": "text/plain", "tokens": ids, "accession": accession, "form": form,
            "filing_date": day, "ciks": [cik] if isinstance(cik, str) else list(cik),
            "sequence": seq, "document_type": type_ or form, "filename": filename,
            "n_tokens": len(ids) if n_tokens is None else n_tokens,
            "text_sha256": sha or hashlib.sha256(text.encode()).hexdigest(),
            "in_v1": False, "extractor": "test"}


SCHEMA = pa.schema([
    ("identifier", pa.string()), ("dataset", pa.string()), ("mime_type", pa.string()),
    ("tokens", pa.list_(pa.int64())), ("accession", pa.string()), ("form", pa.string()),
    ("filing_date", pa.date32()), ("ciks", pa.list_(pa.string())), ("sequence", pa.int32()),
    ("document_type", pa.string()), ("filename", pa.string()), ("n_tokens", pa.int32()),
    ("text_sha256", pa.string()), ("in_v1", pa.bool_()), ("extractor", pa.string())])


class FakeSession:
    """Serves the hub's URLs from memory; records every request."""

    def __init__(self):
        self.routes: dict[str, bytes] = {}
        self.headers: dict[str, str] = {}
        self.calls: list[str] = []

    def get(self, url, **_):
        self.calls.append(url)
        resp = requests.Response()
        resp.url = url
        body = self.routes.get(url)
        resp.status_code = 404 if body is None else 200
        resp.raw = io.BytesIO(body or b"")
        return resp


class World:
    """One corpus directory, one fake hub, a dataset given as lists of rows per file."""

    def __init__(self, tmp: Path, files: list[list[dict]]):
        tok = json.dumps(tokenizer_json()).encode()
        self.tmp = tmp
        self.config = Config(data_dir=tmp / "corpus",
                             open_10k_tokenizer_sha256=hashlib.sha256(tok).hexdigest())
        self.session = FakeSession()
        self.hub = Hub(self.config, session=self.session)
        self.session.routes[self.hub.tokenizer_url()] = tok
        self.set_files(files)

    def set_files(self, files: list[list[dict]], row_group_size: int = 2) -> None:
        listing = []
        for n, rows in enumerate(files):
            path = self.tmp / f"served-{n}.parquet"
            pq.write_table(pa.Table.from_pylist(rows, schema=SCHEMA), path,
                           row_group_size=row_group_size)
            data = path.read_bytes()
            name = f"data/train-{n:05d}-of-{len(files):05d}.parquet"
            listing.append({"type": "file", "path": name, "size": len(data),
                            "lfs": {"oid": hashlib.sha256(data).hexdigest(), "size": len(data)}})
            self.session.routes[self.hub.url(name)] = data
        self.session.routes[self.hub.tree_url()] = json.dumps(listing).encode()
        self.served = [self.tmp / f"served-{n}.parquet" for n in range(len(files))]

    def index(self) -> None:
        from company_corpus.open10k import index
        index.build_index(self.hub, self.config, source=lambda f: str(self.served[f.number]))

    def downloads(self) -> list[str]:
        return [u for u in self.session.calls if u.endswith(".parquet")]


@pytest.fixture
def world(tmp_path):
    return lambda files: World(tmp_path, files)
