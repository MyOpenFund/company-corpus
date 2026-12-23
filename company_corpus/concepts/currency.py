"""Which currency each period is published in, and the rows of each series (TASK-62).

A filer that changes presentation currency (Diageo: GBP 20-Fs to FY2023, USD from the FY2024
20-F) files its older periods again in the new currency, as restated comparatives. The selection
keeps one row per concept, period and unit (``selection.py``). This module decides, the same way
on the F1 and store paths:

* the **published currency** of a period: the currency of the first filing, in dating order,
  that carries the period's flows in a settled currency (a filing whose currency did not settle
  carries no money point: the per-filing rule of ``opendata.fundamentals._filing_currencies``
  dropped them). The period's balances decide only when no flow carries money; the period's own
  selection rows, by ``known_at``, when nothing else does (the store path without vintages);
* the **latest currency** of the issuer: the published currency of its most recent dated period
  (not the latest filing, which a partial 10-K/A or a late amendment in the old currency could
  flip);
* the **published series**: every row in its period's published currency, so a translation into
  a new presentation currency never replaces a value as first published;
* the **restated series**: the rows of the periods published in another currency than the latest
  one, in the latest currency: the filer's own restated figures, never a conversion of ours.

Rows without a currency (share counts, pure ratios) belong to every series. Instants follow the
period ending on their date (annual first, then semi-annual, quarterly, 9-month YTD); a date that
ends no period takes the latest currency.

Guard (spec § guard against a mis-voted filing): ``hold_back_isolated``. A filing whose currency
differs from both its neighbours' (in dating order, EUR then USD then EUR) is a convenience
translation that won its own filing's vote, not a change of presentation currency: its currency
is not used to publish a period, the next filing's is.
"""
from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timezone

_ISO = re.compile(r"^[A-Z]{3}$")
#: The order in which a period ending on a date gives its currency to that date's instants.
INSTANT_OWNERS = ("annual", "semiannual", "quarterly", "ytd9")
_SUMMARY_FREQUENCIES = ("annual", "semiannual", "quarterly")


def _aware(at):
    """A naive ``known_at`` is UTC, as the store writes it (rows may mix both)."""
    return at.replace(tzinfo=timezone.utc) if getattr(at, "tzinfo", 1) is None else at


def row_currency(unit: str | None) -> str | None:
    """The currency of a unit: ``GBP`` for ``GBP`` and ``GBP/shares``; None for ``shares``,
    ``pure`` and any unit that names no ISO currency."""
    numerator = (unit or "").removesuffix("/shares")
    return numerator if _ISO.match(numerator) else None


@dataclass(frozen=True)
class Evidence:
    """One filing's money for a period: its dating key (any comparable value: a date on the F1
    path, ``(instant, filing_ref)`` on the store path), filing and currency."""
    order: object
    filing: str
    currency: str


def _held_back(filing_order: Sequence[tuple[object, str, str]]) -> set[str]:
    """Filings whose currency differs from the filing before and the one after (both settled)."""
    out = set()
    for i in range(1, len(filing_order) - 1):
        before, me, after = filing_order[i - 1][2], filing_order[i][2], filing_order[i + 1][2]
        if me != before and me != after:
            out.add(filing_order[i][1])
    return out


#: The guard's switch (spec § guard against a mis-voted filing), on for both paths. Measured on
#: the 673-issuer corpus and 90 foreign filers (2026-12-23): no such filing, so it changes nothing
#: there today; it stays on so that a convenience translation winning one filing's vote cannot
#: flip a period's currency.
HOLD_BACK_ISOLATED = True


def dated_periods(evidence: Mapping[tuple[date, str], Sequence[Evidence]]) -> set[tuple[date, str]]:
    """The duration periods a filing dates (some money evidence for their flows or balances)."""
    out = set()
    for (end, freq), items in evidence.items():
        if items and freq != "instant":
            out.add((end, freq))
    return out


def period_currencies(periods: Iterable[tuple[date, str]],
                      evidence: Mapping[tuple[date, str], Sequence[Evidence]],
                      rows: Sequence[dict] = (), *,
                      hold_back_isolated: bool = HOLD_BACK_ISOLATED) -> dict[tuple[date, str], str]:
    """``(end, frequency)`` -> published currency, for the duration ``periods``.

    ``evidence[(end, frequency)]`` holds the money filed for the period's flows once it had
    ended, ``evidence[(end, "instant")]`` its balances; the first by ``order`` gives the currency.
    Without evidence the period's own ``rows`` (duration rows of that period, then instants on
    its end) give it, earliest ``known_at`` first. A period with no money anywhere is left out."""
    filings: dict[str, tuple[object, str]] = {}
    for items in evidence.values():
        for e in items:
            cur = filings.get(e.filing)
            if cur is None or e.order < cur[0]:
                filings[e.filing] = (e.order, e.currency)
    ordered = sorted(((o, f, c) for f, (o, c) in filings.items()), key=lambda t: (t[0], t[1]))
    held = _held_back(ordered) if hold_back_isolated else set()

    by_period: dict[tuple[date, str], list[dict]] = {}
    for r in rows:
        if row_currency(r.get("unit")) is None:
            continue
        if r["frequency"] == "instant":
            by_period.setdefault((r["valid_date"], "instant"), []).append(r)
        else:
            by_period.setdefault((r["valid_date"], r["frequency"]), []).append(r)

    def first(items: Sequence[Evidence]) -> str | None:
        settled = sorted((e for e in items), key=lambda e: (e.order, e.filing))
        kept = [e for e in settled if e.filing not in held] or settled
        return kept[0].currency if kept else None

    def from_rows(items: Sequence[dict]) -> str | None:
        if not items:
            return None
        r = min(items, key=lambda r: (_aware(r["known_at"]), r["filing_ref"], r["unit"]))
        return row_currency(r["unit"])

    out = {}
    for end, freq in periods:
        cur = (first(evidence.get((end, freq), ())) or first(evidence.get((end, "instant"), ()))
               or from_rows(by_period.get((end, freq), []))
               or from_rows(by_period.get((end, "instant"), [])))
        if cur is not None:
            out[(end, freq)] = cur
    return out


def latest_currency(currencies: Mapping[tuple[date, str], str]) -> str | None:
    """The published currency of the most recent period (on one end date, annual first)."""
    rank = {f: i for i, f in enumerate(INSTANT_OWNERS)}
    keys = [k for k in currencies if k[1] in _SUMMARY_FREQUENCIES] or list(currencies)
    if not keys:
        return None
    end, freq = max(keys, key=lambda k: (k[0], -rank.get(k[1], len(rank))))
    return currencies[(end, freq)]


def _instant_currency(currencies: Mapping[tuple[date, str], str]) -> dict[date, str]:
    out: dict[date, str] = {}
    for freq in reversed(INSTANT_OWNERS):  # the first owner wins: written last
        for (end, f), cur in currencies.items():
            if f == freq:
                out[end] = cur
    return out


@dataclass
class CurrencySplit:
    """The rows of one issuer, split into its series (see the module doc)."""
    currencies: dict[tuple[date, str], str]   # published currency per duration period
    latest: str | None                         # the issuer's latest currency
    published: list[dict]
    restated: list[dict]                       # only periods published in another currency
    # (end, frequency) -> concepts with a value in another currency but none in the published one
    dropped: dict[tuple[date, str], tuple[str, ...]] = field(default_factory=dict)
    # (date, currency or None) -> concept -> its instant row: a period takes the balances of its
    # own currency, whatever currency another period ending that day was published in
    instants: dict[tuple[date, str | None], dict[str, dict]] = field(default_factory=dict)

    def currency_of(self, end: date, frequency: str) -> str | None:
        return self.currencies.get((end, frequency))

    def instants_in(self, end: date, currency: str | None) -> dict[str, dict]:
        """The balances dated ``end`` in ``currency``, plus those without a currency."""
        return {**self.instants.get((end, None), {}), **self.instants.get((end, currency), {})}


def currency_view(rows: Iterable[dict], currency: str) -> list[dict]:
    """The rows in ``currency`` and the rows without a currency: one currency's series, every
    period included (what a TTM or an average in that currency may read)."""
    return [r for r in rows if row_currency(r.get("unit")) in (None, currency)]


def split_by_currency(rows: Sequence[dict], currencies: Mapping[tuple[date, str], str], *,
                      dated: Collection[tuple[date, str]] | None = None) -> CurrencySplit:
    """Split the selection ``rows`` (derived quarters included) by the published currencies.

    ``dated``: the periods a filing dates (with evidence); when given and not empty, only they
    decide the latest currency, so a period known only from its rows (a dividend declared before
    its period ended) never does."""
    currencies = dict(currencies)
    latest = latest_currency({k: v for k, v in currencies.items() if k in dated}
                             if dated else currencies) or latest_currency(currencies)
    at_instant = _instant_currency(currencies)

    def published_currency(r: dict) -> str | None:
        if r["frequency"] == "instant":
            return at_instant.get(r["valid_date"], latest)
        return currencies.get((r["valid_date"], r["frequency"]), latest)

    published, restated = [], []
    instants: dict[tuple[date, str | None], dict[str, dict]] = {}
    # (end, frequency) -> concept -> the currencies it has a value in, for that period
    seen: dict[tuple[date, str], dict[str, set[str]]] = {}
    ends: dict[date, list[tuple[date, str]]] = {}
    for key in currencies:
        ends.setdefault(key[0], []).append(key)
    for r in rows:
        cur = row_currency(r.get("unit"))
        pub = published_currency(r)
        if r["frequency"] == "instant":
            instants.setdefault((r["valid_date"], cur), {})[r["concept"]] = r
        if cur is None:
            published.append(r)
            if pub is not None and pub != latest:
                restated.append(r)
            continue
        keys = (ends.get(r["valid_date"], []) if r["frequency"] == "instant"
                else [(r["valid_date"], r["frequency"])])
        for key in keys:
            seen.setdefault(key, {}).setdefault(r["concept"], set()).add(cur)
        if pub is None or cur == pub:
            published.append(r)
        elif cur == latest:
            restated.append(r)
    dropped = {}
    for key, concepts in seen.items():
        if key not in currencies:
            continue
        missing = sorted(c for c, units in concepts.items() if currencies[key] not in units)
        if missing:
            dropped[key] = tuple(missing)
    return CurrencySplit(currencies, latest, published, restated, dropped, instants)


def hiding_rows(rows: Iterable[dict], currencies: Mapping[tuple[date, str], str]) -> list[dict]:
    """The rows that may hide a 6-month period (``hidden_semiannual``): a quarter ending on a
    half-year's end hides it only when both were first published in the same currency, so a
    quarter that exists only as a comparative in a new presentation currency never hides a
    half-year published in the old one (spec § Acceptance)."""
    out = []
    for r in rows:
        if r["frequency"] == "quarterly":
            half = currencies.get((r["valid_date"], "semiannual"))
            mine = currencies.get((r["valid_date"], "quarterly"))
            if half is not None and mine is not None and half != mine:
                continue
        out.append(r)
    return out
