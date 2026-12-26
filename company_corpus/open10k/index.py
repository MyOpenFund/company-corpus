"""A local index of the dataset: every column but the texts, one small Parquet per data file.

Read remotely by DuckDB, which fetches only those columns (about 130 MB of 31 GB). A file already
indexed is not read again. The import checks each row it uses against the data file itself, whose
hash is checked, so a wrong index cannot attach a text to another filing.
"""
from __future__ import annotations

import os
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb

from ..config import Config
from .hub import DataFile, Hub

COLUMNS = ("accession", "form", "filing_date", "ciks", "sequence", "document_type", "filename",
           "mime_type", "n_tokens", "text_sha256")
class IndexMismatch(RuntimeError):
    """The index does not describe the data files: nothing may be imported from it. Remedy:
    delete the ``index`` folder and build it again."""


#: Data files indexed at once: remote reads that mostly wait.
WORKERS = 6


def index_dir(config: Config) -> Path:
    return config.open_10k_dir / "index"


def index_file(config: Config, number: int) -> Path:
    return index_dir(config) / f"{number:05d}.parquet"


def _quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_index(hub: Hub, config: Config, *, files: Collection[int] | None = None,
                source: Callable[[DataFile], str] | None = None) -> int:
    """Index the data files not indexed yet (all, or the numbers in ``files``); returns how many
    were. ``source`` gives a file's path or URL: by default a local copy, else its URL."""
    todo = [f for f in hub.files() if (files is None or f.number in files)
            and not index_file(config, f.number).is_file()]
    if not todo:
        return 0
    index_dir(config).mkdir(parents=True, exist_ok=True)

    def where(f: DataFile) -> str:
        return str(hub.local(f)) if hub.local(f).is_file() else hub.url(f.name)

    source = source or where
    sources = {f: source(f) for f in todo}
    con = duckdb.connect()
    try:
        con.execute("SET enable_progress_bar=false")
        if any(s.startswith("https://") for s in sources.values()):
            con.execute("INSTALL httpfs")
            con.execute("LOAD httpfs")
            con.execute(f"SET http_retries={int(config.max_retries) + 3}")

        def one(f: DataFile) -> None:
            final = index_file(config, f.number)
            tmp = final.with_name(final.name + ".tmp")
            try:
                con.cursor().execute(
                    f"COPY (SELECT {f.number} AS file, file_row_number AS row, "
                    f"{', '.join(COLUMNS)} FROM read_parquet({_quoted(sources[f])}, "
                    f"file_row_number=true) ORDER BY row) TO {_quoted(str(tmp))} "
                    "(FORMAT parquet, COMPRESSION zstd)")
                os.replace(tmp, final)
            finally:
                tmp.unlink(missing_ok=True)

        with ThreadPoolExecutor(WORKERS) as pool:
            for future in [pool.submit(one, f) for f in todo]:
                future.result()
    finally:
        con.close()
    return len(todo)
