"""What the SEC's submissions archive on disk says of a filing: its hour, the company's name.

Read only, no request (``opendata.submissions`` fetches that archive). An issuer without an
archive, or with a damaged one, gives nothing: the hour and the name stay unknown.
"""
from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone

from ..config import Config, normalize_cik
from ..filings_md.accepted import acceptance_datetimes
from ..naming import NamePeriod, parse_former_names
from ..opendata.submissions import ArchiveCorrupt, ArchiveMissing, SubmissionsArchive, load_archive

log = logging.getLogger(__name__)


class _Disk:
    """The archive served to :func:`acceptance_datetimes` in place of the SEC."""

    def __init__(self, archive: SubmissionsArchive):
        bodies = [archive.main, *archive.pages]
        self._by_name = {f.name: body for f, body in zip(archive.files, bodies)}

    def get_json(self, url: str) -> dict:
        return self._by_name[url.rsplit("/", 1)[-1]]


@dataclass(frozen=True)
class _Issuer:
    name: str | None = None
    periods: tuple[NamePeriod, ...] = ()
    times: dict[str, str | None] = field(default_factory=dict)


class SecArchive:
    def __init__(self, config: Config, *, accessions: Collection[str] | None = None):
        """``config.data_dir`` is the corpus holding the archive. ``accessions``: the only
        filings whose times are kept in memory (all of them by default)."""
        self.config = config
        self.corrupt: list[str] = []
        self._accessions = accessions
        self._issuers: dict[str, _Issuer] = {}  # each archive is read once per run

    def _issuer(self, cik: str) -> _Issuer:
        cik = normalize_cik(cik)
        if cik not in self._issuers:
            self._issuers[cik] = self._read(cik)
        return self._issuers[cik]

    def _read(self, cik: str) -> _Issuer:
        try:
            archive = load_archive(self.config, cik)
        except ArchiveMissing:
            return _Issuer()
        except ArchiveCorrupt as exc:
            log.warning("open-10k: submissions archive of %s not used: %s", cik, exc)
            self.corrupt.append(cik)
            return _Issuer()
        times = acceptance_datetimes(
            cik, _Disk(archive), clock_zone=self.config.accepted_at_zone,
            midnight_is_placeholder=self.config.accepted_at_midnight_is_placeholder)
        if self._accessions is not None:
            times = {a: t for a, t in times.items() if a in self._accessions}
        periods = tuple(p for p in parse_former_names(archive.main.get("formerNames")) if p.name)
        return _Issuer(archive.main.get("name") or None, periods, times)

    def accepted_at(self, cik: str, accession: str, filing_date: date) -> str | None:
        """The filing's acceptance time (New York, with its offset), None when unknown or when it
        cannot be a real one. Without a time a filing counts as public at the end of its filing
        day, so a doubtful time is dropped only when it is earlier than that:

        - midnight, in New York or in UTC: a date written as a time;
        - outside EDGAR's opening hours (``Config.open_10k_acceptance_hours``), or on a day
          before the filing date, unless it is in the evening after the cut-off
          (``open_10k_acceptance_cutoff``) and at most ``open_10k_acceptance_max_days_before``
          days before: only then does EDGAR date a filing at a later day.

        A time after the filing day is kept: the SEC says the filing was public later."""
        text = self._issuer(cik).times.get(accession)
        if text is None:
            return None
        at = datetime.fromisoformat(text)
        if at.date() > filing_date:
            return text
        if at.astimezone(timezone.utc).time() == time(0):
            return None
        first, last = (time.fromisoformat(h) for h in self.config.open_10k_acceptance_hours)
        if not first <= at.time() <= last:
            return None
        if at.date() < filing_date and (
                at.time() < time.fromisoformat(self.config.open_10k_acceptance_cutoff)
                or (filing_date - at.date()).days > self.config.open_10k_acceptance_max_days_before):
            return None
        return text

    def current_name(self, cik: str) -> str | None:
        return self._issuer(cik).name

    def name(self, cik: str, day: date) -> str | None:
        """The name in effect on ``day``, None when the archive does not say. Stricter than
        ``naming.name_as_of``, which answers today's name for a day before the first window: on
        an old filing that would be a name nobody knew yet."""
        issuer = self._issuer(cik)
        for p in issuer.periods:
            if (p.start is None or p.start <= day) and (p.end is None or day <= p.end):
                return p.name
        if all(p.end is not None and day > p.end for p in issuer.periods):
            return issuer.name
        return None
