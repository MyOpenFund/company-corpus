"""The pinned dataset on Hugging Face: its file list, its files, its tokenizer.

Requests carry a neutral client name: never the contact the SEC asks for, nor this project's
name. Every file is checked against the size and SHA-256 published for the pinned commit.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import requests

from ..config import Config
from ..storage import _atomic_write_text

HUB = "https://huggingface.co"
CLIENT = "open-dataset-client/1.0"
_DATA_FILE = re.compile(r"data/train-(\d{5})-of-(\d{5})\.parquet")
_BLOCK = 1 << 20
#: Free space kept beside the file being downloaded.
_SPARE_BYTES = 200_000_000


class DataFileError(RuntimeError):
    """A data file that could not be fetched, or is not the published one."""


@dataclass(frozen=True)
class DataFile:
    number: int
    name: str
    size: int
    sha256: str


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


class Hub:
    def __init__(self, config: Config, *, session=None,
                 sleep: Callable[[float], None] = time.sleep):
        self.config = config
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = CLIENT
        self._sleep = sleep

    def tree_url(self) -> str:
        c = self.config
        return f"{HUB}/api/datasets/{c.open_10k_dataset}/tree/{c.open_10k_revision}/data?limit=1000"

    def url(self, name: str) -> str:
        c = self.config
        return f"{HUB}/datasets/{c.open_10k_dataset}/resolve/{c.open_10k_revision}/{name}"

    def tokenizer_url(self) -> str:
        c = self.config
        return f"{HUB}/{c.open_10k_tokenizer}/resolve/{c.open_10k_tokenizer_revision}/tokenizer.json"

    def _get(self, url: str) -> bytes:
        resp = self.session.get(url, timeout=self.config.download_timeout)
        resp.raise_for_status()
        return resp.content

    def files(self) -> list[DataFile]:
        """The data files, in order; asked once, then read from the working folder."""
        cached = self.config.open_10k_dir / "files.json"
        if cached.is_file():
            listing = json.loads(cached.read_text(encoding="utf-8"))
        else:
            listing = json.loads(self._get(self.tree_url()))
        out, announced = [], set()
        for entry in listing:
            m = _DATA_FILE.fullmatch(entry.get("path", ""))
            if m:
                announced.add(int(m.group(2)))
                out.append(DataFile(int(m.group(1)), entry["path"], entry["lfs"]["size"],
                                    entry["lfs"]["oid"]))
        out.sort(key=lambda f: f.number)
        if announced != {len(out)} or [f.number for f in out] != list(range(len(out))):
            raise DataFileError(f"the dataset's file list is not complete: {len(out)} file(s), "
                                f"{sorted(announced)} announced")
        if not cached.is_file():
            _atomic_write_text(cached, json.dumps(listing, indent=1) + "\n")
        return out

    def tokenizer(self) -> Path:
        """The pinned tokenizer, downloaded once (its reader checks its hash)."""
        path = self.config.open_10k_dir / "tokenizer.json"
        if not path.is_file():
            _atomic_write_text(path, self._get(self.tokenizer_url()).decode("utf-8"))
        return path

    def local(self, f: DataFile) -> Path:
        return self.config.open_10k_dir / "files" / Path(f.name).name

    def download(self, f: DataFile, dest: Path) -> None:
        """``f`` at ``dest``, checked; nothing is left there on a failure. Network failures are
        retried as the corpus does elsewhere (``Config.max_retries``)."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        free = _free_bytes(dest.parent)
        if free < f.size + _SPARE_BYTES:
            raise DataFileError(f"{f.name}: {f.size + _SPARE_BYTES} bytes of free space needed, "
                                f"{free} free at {dest.parent}")
        part = dest.with_name(dest.name + ".part")
        for attempt in range(self.config.max_retries + 1):
            try:
                self._stream(f, part)
                part.replace(dest)
                return
            except (requests.RequestException, OSError, DataFileError) as exc:
                part.unlink(missing_ok=True)
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if attempt == self.config.max_retries or status in (401, 403, 404):
                    raise DataFileError(f"{f.name}: {exc}") from exc
                self._sleep(2.0 ** attempt)
            except BaseException:
                part.unlink(missing_ok=True)
                raise

    def _stream(self, f: DataFile, part: Path) -> None:
        digest, size = hashlib.sha256(), 0
        with self.session.get(self.url(f.name), stream=True,
                              timeout=self.config.timeout) as resp:
            resp.raise_for_status()
            with part.open("wb") as out:
                for block in resp.iter_content(_BLOCK):
                    out.write(block)
                    digest.update(block)
                    size += len(block)
        if size != f.size or digest.hexdigest() != f.sha256:
            raise DataFileError(f"{size} bytes, sha256 {digest.hexdigest()[:12]}…: not the "
                                f"published file ({f.size} bytes, {f.sha256[:12]}…)")
