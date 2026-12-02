"""EDGAR acceptance datetimes per accession, written in New York time."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_BASE = "https://data.sec.gov/submissions/"


def _convert(value, zone: ZoneInfo, midnight_is_placeholder: bool) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    try:
        instant = datetime.fromisoformat(text)
    except ValueError:
        return None
    if instant.tzinfo is None:  # no zone at all (incl. date-only): fail closed
        return None
    local = instant.astimezone(zone)
    if midnight_is_placeholder and (local.hour, local.minute, local.second, local.microsecond) == (0, 0, 0, 0):
        return None
    return local.isoformat(timespec="seconds")


def _collect(columns: dict, zone, placeholder, out: dict[str, str | None]) -> None:
    accessions = columns.get("accessionNumber") or []
    stamps = columns.get("acceptanceDateTime") or []
    for i, accession in enumerate(accessions):
        out[accession] = _convert(stamps[i] if i < len(stamps) else None, zone, placeholder)


def acceptance_datetimes(cik: str, fetcher, *, clock_zone: str,
                         midnight_is_placeholder: bool = True) -> dict[str, str | None]:
    """Map each accession (dashed) of ``cik`` to its acceptance instant, or None.

    ``acceptanceDateTime`` in the submissions JSON is UTC (checked against real filings:
    JSON "2024-08-01T22:03:34.000Z" = the filing's .hdr.sgml ``<ACCEPTANCE-DATETIME>``
    20240801180334, which is Eastern: same instant). A trailing Z is honoured as UTC and an
    explicit offset as written; a value with no zone at all is None (fail closed). The instant
    is written in ``clock_zone`` (``Config.accepted_at_zone``, "America/New_York") with its
    offset, e.g. "2024-08-01T18:03:34-04:00". Conversion starts from an unambiguous instant,
    so DST switch hours cannot raise.

    ``midnight_is_placeholder`` (``Config.accepted_at_midnight_is_placeholder``): old filings
    carry a date-only placeholder written T05:00:00Z (= midnight Eastern); a local time of
    exactly 00:00:00 then gives None. Missing, empty, null, date-only or unparsable values
    give None too. One request for the recent block plus one per ``filings.files`` page.
    """
    zone = ZoneInfo(clock_zone)
    root = fetcher.get_json(f"{_BASE}CIK{int(cik):010d}.json")
    filings = root.get("filings") or {}
    out: dict[str, str | None] = {}
    _collect(filings.get("recent") or {}, zone, midnight_is_placeholder, out)
    for page in filings.get("files") or []:
        _collect(fetcher.get_json(f"{_BASE}{page['name']}") or {}, zone, midnight_is_placeholder, out)
    return out
