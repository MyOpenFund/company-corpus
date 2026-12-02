"""EDGAR acceptance datetimes per accession, in New York time."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

_BASE = "https://data.sec.gov/submissions/"


def _localise(value, zone: ZoneInfo) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1]
    try:
        naive = datetime.fromisoformat(text)
    except ValueError:
        return None
    if naive.tzinfo is not None:
        return None
    # fold=0 (zoneinfo default): an ambiguous hour takes the first occurrence, a
    # non-existent hour is read with the offset in force before the switch; never raises.
    return naive.replace(tzinfo=zone).isoformat(timespec="seconds")


def _collect(columns: dict, zone: ZoneInfo, out: dict[str, str | None]) -> None:
    accessions = columns.get("accessionNumber") or []
    stamps = columns.get("acceptanceDateTime") or []
    for i, accession in enumerate(accessions):
        out[accession] = _localise(stamps[i] if i < len(stamps) else None, zone)


def acceptance_datetimes(cik: str, fetcher, *, clock_zone: str) -> dict[str, str | None]:
    """Map each accession (dashed) of ``cik`` to its acceptance time with offset, or None.

    The submissions JSON ends its ``acceptanceDateTime`` with "Z" but the value is EDGAR's
    own Eastern clock reading, not UTC (it equals the ``<ACCEPTANCE-DATETIME>`` of the
    filing's .hdr.sgml). It is read as a naive datetime and localised in ``clock_zone``
    (``Config.edgar_clock_zone``, "America/New_York"), so offsets follow DST. Missing,
    empty or unparsable values give None. One request for the recent block plus one per
    ``filings.files`` page. A time falling in a DST switch hour is resolved by zoneinfo's
    default fold (first occurrence / pre-switch offset), never an error.
    """
    zone = ZoneInfo(clock_zone)
    root = fetcher.get_json(f"{_BASE}CIK{int(cik):010d}.json")
    filings = root.get("filings") or {}
    out: dict[str, str | None] = {}
    _collect(filings.get("recent") or {}, zone, out)
    for page in filings.get("files") or []:
        _collect(fetcher.get_json(f"{_BASE}{page['name']}") or {}, zone, out)
    return out
