"""What the SEC's submissions archive on disk says of a filing: its hour, the company's name.

Read only, no request (``opendata.submissions`` fetches that archive). An issuer without an
archive, or with a damaged one, gives nothing: the hour and the name stay unknown.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time

from ..config import Config, normalize_cik
from ..filings_md.accepted import acceptance_datetimes
from ..naming import parse_former_names
from ..opendata.submissions import ArchiveCorrupt, ArchiveMissing, SubmissionsArchive, load_archive

log = logging.getLogger(__name__)


class _Disk:
    """The archive served to :func:`acceptance_datetimes` in place of the SEC."""

    def __init__(self, archive: SubmissionsArchive):
        bodies = [archive.main, *archive.pages]
        self._by_name = {f.name: body for f, body in zip(archive.files, bodies)}

    def get_json(self, url: str) -> dict:
        return self._by_name[url.rsplit("/", 1)[-1]]


class SecArchive:
    def __init__(self, config: Config):
        """``config.data_dir`` is the corpus holding the archive."""
        self.config = config
        self.corrupt: list[str] = []
        self._last: tuple[str, SubmissionsArchive | None] | None = None

    def _load(self, cik: str) -> SubmissionsArchive | None:
        cik = normalize_cik(cik)
        if self._last is None or self._last[0] != cik:
            archive = None
            try:
                archive = load_archive(self.config, cik)
            except ArchiveMissing:
                pass
            except ArchiveCorrupt as exc:
                log.warning("open-10k: submissions archive of %s not used: %s", cik, exc)
                if cik not in self.corrupt:
                    self.corrupt.append(cik)
            self._last = (cik, archive)
        return self._last[1]

    def acceptance(self, cik: str) -> dict[str, str | None]:
        """accession -> acceptance time (New York, with its offset), None when unknown: the
        midnight placeholder of old filings, or a time outside
        ``Config.open_10k_acceptance_hours``."""
        archive = self._load(cik)
        if archive is None:
            return {}
        first, last = (time.fromisoformat(h) for h in self.config.open_10k_acceptance_hours)
        stamps = acceptance_datetimes(
            cik, _Disk(archive), clock_zone=self.config.accepted_at_zone,
            midnight_is_placeholder=self.config.accepted_at_midnight_is_placeholder)
        return {a: s if s and first <= datetime.fromisoformat(s).time() <= last else None
                for a, s in stamps.items()}

    def current_name(self, cik: str) -> str | None:
        archive = self._load(cik)
        return (archive.main.get("name") or None) if archive else None

    def name(self, cik: str, day: date) -> str | None:
        """The name in effect on ``day``, None when the archive does not say. Stricter than
        ``naming.name_as_of``, which answers today's name for a day before the first window: on
        an old filing that would be a name nobody knew yet."""
        archive = self._load(cik)
        if archive is None:
            return None
        periods = [p for p in parse_former_names(archive.main.get("formerNames")) if p.name]
        for p in periods:
            if (p.start is None or p.start <= day) and (p.end is None or day <= p.end):
                return p.name
        if all(p.end is not None and day > p.end for p in periods):
            return archive.main.get("name") or None
        return None
