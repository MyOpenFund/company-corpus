"""When a filing became public, and how we know it."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from .config import Config
from .models import FilingRecord
from .opendata.fundamentals import KnownAtClock

#: EDGAR's acceptance time (``FilingRecord.accepted_at``).
ACCEPTANCE = "acceptance"
#: The hour is unknown: the end of the filing day in New York. EDGAR dates a filing accepted
#: after its evening cut-off at the next business day, so this is never before the real time.
FILING_DAY_END = "filing_day_end"


def filing_known_at(record: FilingRecord, config: Config | None = None, *,
                    now: datetime | None = None) -> tuple[datetime | None, str | None]:
    """``(instant in UTC, basis)`` for any filing: :data:`ACCEPTANCE` or :data:`FILING_DAY_END`,
    ``(None, None)`` without a usable date. The rule and its parameters are the store's
    (:class:`KnownAtClock`, ``Config.store_known_at_fallback_*``). Computed, never stored."""
    clock = KnownAtClock.of(config or Config(), now or datetime.now(timezone.utc))
    times = {}
    if record.accepted_at:
        times[record.accession] = datetime.fromisoformat(record.accepted_at)
    at, fell_back = clock.resolve(record.accession, record.filing_date, times, Counter())
    if at is None:
        return None, None
    return at.astimezone(timezone.utc), FILING_DAY_END if fell_back else ACCEPTANCE
