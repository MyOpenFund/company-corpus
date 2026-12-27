"""Curated financial concepts + period grouping for SEC XBRL company facts.

The SEC `companyfacts` API returns hundreds of raw XBRL concepts. For the RAG we
distil a curated ~40 line items (income statement / balance sheet / cash flow /
per-share) and compute a block of **derived metrics** on top of them (total debt,
EBITDA, net debt, free cash flow, margins, returns, and leverage / coverage /
liquidity ratios -- see :func:`compute_derived`). Everything is grouped into
**one summary per reporting period as the company reports it** (annual /
quarterly / semi-annual), each carrying its publication (filing) date. The full
raw JSON is kept separately for exhaustivity.

Fact points carry: ``start``/``end`` (duration vs instant), ``val``, ``unit``,
``accn``, ``fy``, ``fp`` (``FY``/``Q1``-``Q3``), ``form``, ``filed`` (= the
publication date). Duration items (revenue, cash flow) are matched to the period
length; instant items (balance-sheet) are matched to the period end. Restatements
are resolved by taking the latest ``filed``.
"""

from __future__ import annotations

import dataclasses
import html
import itertools
import math
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Literal

from .concepts.dictionary import load_dictionary

# A bare ISO-4217 currency unit (e.g. "USD", "EUR"), as opposed to composite or
# non-monetary XBRL units like "USD/shares", "shares" or "pure".
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True)
class Concept:
    """A curated line item, with fallback XBRL tags in priority order."""

    key: str
    label: str
    tags: tuple[str, ...]
    instant: bool          # True = balance-sheet (point-in-time); False = duration
    unit: str = "USD"      # expected unit (USD / USD/shares / shares)


# The curated set comes from the dictionary (``concepts/concepts.json`` and the us-gaap table
# ``concepts/tags/us_gaap.json``), so every pillar shares its keys and labels. Tags here feed only
# the generic ``summaries_from_flat``; the SEC path goes through ``concepts.selection``.
# Order = display order in the summary.
_UNIT_OF_KIND = {"money": "USD", "money/shares": "USD/shares", "shares": "shares"}
_US_DICTIONARY = load_dictionary(("us_gaap",))


def _us_tags(key: str) -> tuple[str, ...]:
    """The us-gaap table's tags for a concept; empty when that table does not carry it."""
    entry = _US_DICTIONARY.table("us-gaap").entries.get(key)
    return entry.all_tags if entry is not None else ()


CONCEPTS: tuple[Concept, ...] = tuple(
    Concept(c.key, c.label,
            tuple(t.split(":", 1)[1] for t in _us_tags(c.key)),
            c.instant, _UNIT_OF_KIND[c.kind])
    for c in _US_DICTIONARY.concepts.values())

CONCEPTS_BY_KEY = {c.key: c for c in CONCEPTS}

# M1: the single source of truth for reported-line-item labels, keyed by concept
# key. Every pillar's *reported* rows take their human label from here via
# :func:`rows_from_base`, so a register mapper that only knows the machine key
# ("revenue") no longer carries its own label and all three pillars agree on one
# canonical label per concept. The keys are the curated superset (the IFRS pack
# and every register mapper emit a subset of these keys), so this map covers them
# all. Derived / TTM labels are engine-supplied (from DERIVED / DERIVED_TTM) and
# are NOT overridden here.
CONCEPT_LABELS: dict[str, str] = {c.key: c.label for c in CONCEPTS}

# Flow concepts summed over a trailing-twelve-month window for the TTM block.
#: A ``chain_first`` concept (dictionary ``rank``) must not join these: its TTM Q4 (FY - 9M) would
#: not check that both come from one tag, as its derived quarters do.
_TTM_FLOW_KEYS: tuple[str, ...] = (
    "revenue", "net_income", "operating_income", "gross_profit",
    "dep_amort", "cfo", "capex", "interest_expense",
)

#: Upper bound on the candidate combinations tried for one TTM metric resting on ambiguous
#: quarters (spec 14 §5.3). Past it, the metric is marked a gap without trying, conservatively.
#: The measured maximum is 2 candidates per quarter, so 64 covers 6 ambiguous quarters in a window.
MAX_COMBINATIONS: int = 64


@dataclass
class FlowSeries:
    """Per-concept flow values bucketed by duration, for TTM reconstruction.

    ``quarterly``/``annual``/``ytd9`` map concept key -> {period_end: value} for,
    respectively, ~3-month standalone quarters, ~full fiscal years, and ~9-month
    year-to-date cumulatives (used to derive the unreported Q4 = FY - 9M).
    """

    quarterly: dict[str, dict[date, float]]
    annual: dict[str, dict[date, float]]
    ytd9: dict[str, dict[date, float]]
    # concept key -> {period_end: period_start} of the kept annual / 9-month row; empty when the
    # source carries no starts. FY - 9M pairs the two sharing a start (as the derived quarters do).
    # A start is None when the chosen point carries none.
    annual_start: dict[str, dict[date, date | None]] = field(default_factory=dict)
    ytd9_start: dict[str, dict[date, date | None]] = field(default_factory=dict)


@dataclass(frozen=True)
class Derived:
    """A computed metric (ratio or aggregate) derived from reported concepts."""

    key: str
    label: str
    unit: str  # USD | USD/shares | x (multiple) | % (percent)
    annual_only: bool = False  # ratio mixing a balance-sheet stock with a flow


# Display order for the derived block. The aggregates (total debt, EBITDA, net
# debt, FCF) are the inputs the user explicitly asked for; the ratios build on
# them. Each is emitted only when every input concept is present for the period.
DERIVED: tuple[Derived, ...] = (
    # Aggregates
    Derived("total_debt", "Total debt", "USD"),
    Derived("total_debt_incl_leases", "Total debt incl. leases", "USD"),
    Derived("net_debt", "Net debt", "USD"),
    Derived("net_cash", "Net cash position (incl. ST+LT investments)", "USD"),
    Derived("ebitda", "EBITDA", "USD"),
    Derived("free_cash_flow", "Free cash flow", "USD"),
    Derived("working_capital", "Working capital", "USD"),
    Derived("tangible_book_value", "Tangible book value", "USD"),
    Derived("nopat", "NOPAT (op. income after tax)", "USD", annual_only=True),
    Derived("invested_capital", "Invested capital", "USD"),
    # Margins (%)
    Derived("gross_margin", "Gross margin", "%"),
    Derived("operating_margin", "Operating margin", "%"),
    Derived("net_margin", "Net margin", "%"),
    Derived("ebitda_margin", "EBITDA margin", "%"),
    Derived("fcf_margin", "FCF margin", "%"),
    # Returns (%) — stock/flow ratio -> annual only (same rationale as asset_turnover)
    Derived("roe", "Return on common equity", "%", annual_only=True),
    Derived("roa", "Return on assets", "%", annual_only=True),
    Derived("roic", "Return on invested capital", "%", annual_only=True),
    Derived("effective_tax_rate", "Effective tax rate", "%"),
    # Expense intensities & payout / quality (%) — flow/flow, meaningful at any frequency
    Derived("capex_intensity", "Capex intensity (capex / revenue)", "%"),
    Derived("rnd_intensity", "R&D intensity", "%"),
    Derived("sga_ratio", "SG&A / revenue", "%"),
    Derived("dividend_payout", "Dividend payout (dividends / net income)", "%"),
    Derived("total_payout", "Total payout (div + buybacks / FCF)", "%"),
    Derived("cash_conversion", "Cash conversion (FCF / net income)", "%"),
    # Leverage / coverage (multiples)
    Derived("debt_to_equity", "Debt / equity", "x"),
    Derived("debt_to_assets", "Debt / assets", "x"),
    Derived("net_debt_to_ebitda", "Net debt / EBITDA", "x", annual_only=True),
    Derived("interest_coverage", "Interest coverage (op. income / interest)", "x"),
    Derived("cfo_to_debt", "CFO / total debt", "x", annual_only=True),
    Derived("fcf_to_debt", "FCF / total debt", "x", annual_only=True),
    # Liquidity (multiples)
    Derived("current_ratio", "Current ratio", "x"),
    Derived("quick_ratio", "Quick ratio", "x"),
    Derived("cash_ratio", "Cash ratio", "x"),
    # Efficiency / per share
    Derived("asset_turnover", "Asset turnover", "x", annual_only=True),
    Derived("dso", "Days sales outstanding", "days", annual_only=True),
    Derived("dio", "Days inventory outstanding", "days", annual_only=True),
    Derived("dpo", "Days payable outstanding", "days", annual_only=True),
    Derived("ccc", "Cash conversion cycle", "days", annual_only=True),
    Derived("book_value_per_share", "Book value per common share", "USD/shares"),
    Derived("tangible_book_value_per_share", "Tangible book value per share", "USD/shares"),
)

DERIVED_BY_KEY = {d.key: d for d in DERIVED}

# Metrics that are low-information for financial-sector issuers (banks / insurers
# have no classified balance sheet, no COGS, and treat interest and cash as
# operating items). These are NOT dropped -- each derived metric carries a
# `sector_relevant` flag, False for these keys when the issuer's SIC is financial,
# so the corpus stays complete and consistent regardless of SIC availability.
SECTOR_SENSITIVE: frozenset[str] = frozenset({
    "ebitda", "ebitda_margin", "net_debt", "net_cash", "net_debt_to_ebitda",
    "interest_coverage", "current_ratio", "quick_ratio", "cash_ratio", "working_capital",
    "asset_turnover", "gross_margin", "total_debt_incl_leases",
    # Tier 2 metrics that are non-meaningful for banks/insurers (no COGS/inventory,
    # capex/cash treated as operating, ROIC not the standard capital metric).
    "roic", "nopat", "invested_capital", "cfo_to_debt", "fcf_to_debt",
    "capex_intensity", "dso", "dio", "dpo", "ccc",
    # TTM variants (Phase B)
    "ebitda_margin_ttm", "net_debt_to_ebitda_ttm", "interest_coverage_ttm",
    "asset_turnover_ttm", "gross_margin_ttm",
})


# Bloomberg-aligned trailing-twelve-month ratios. Numerators are TTM flows; ROA /
# ROE / asset-turnover denominators are a 2-point average (current + year-ago
# period-end); leverage uses point-in-time net debt over TTM EBITDA. All %/x.
DERIVED_TTM: tuple[Derived, ...] = (
    Derived("roa_ttm", "Return on assets (TTM)", "%"),
    Derived("roe_ttm", "Return on equity (TTM)", "%"),
    Derived("net_margin_ttm", "Net margin (TTM)", "%"),
    Derived("operating_margin_ttm", "Operating margin (TTM)", "%"),
    Derived("gross_margin_ttm", "Gross margin (TTM)", "%"),
    Derived("ebitda_margin_ttm", "EBITDA margin (TTM)", "%"),
    Derived("fcf_margin_ttm", "FCF margin (TTM)", "%"),
    Derived("asset_turnover_ttm", "Asset turnover (TTM)", "x"),
    Derived("net_debt_to_ebitda_ttm", "Net debt / EBITDA (TTM)", "x"),
    Derived("interest_coverage_ttm", "Interest coverage (TTM, EBITDA/interest)", "x"),
)
DERIVED_TTM_BY_KEY = {d.key: d for d in DERIVED_TTM}


def compute_ttm_derived(
    *, t12: dict[str, float | None], avg_assets: float | None,
    avg_equity: float | None, pit_net_debt: float | None,
    is_financial: bool | None = False,
) -> dict[str, dict]:
    """Bloomberg-style TTM ratios from trailing-12m flows and average balances.

    Leverage / coverage multiples (net_debt_to_ebitda_ttm, interest_coverage_ttm)
    are emitted as-is even when EBITDA is negative — this is intentional; callers
    that want to suppress negative-denominator multiples should filter downstream.
    """
    out: dict[str, dict] = {}

    def put(key: str, val: float | None) -> None:
        if val is None or (isinstance(val, float) and val != val):
            return
        d = DERIVED_TTM_BY_KEY[key]
        out[key] = {"value": val, "unit": d.unit, "label": d.label,
                    "sector_relevant": _sector_relevant(is_financial, key)}

    def div(a, b):
        return a / b if (a is not None and b not in (None, 0)) else None

    def div_pos(a, b):
        return a / b if (a is not None and b is not None and b > 0) else None

    def pct(a, b):
        r = div(a, b)
        return r * 100 if r is not None else None

    def pct_pos(a, b):
        r = div_pos(a, b)
        return r * 100 if r is not None else None

    rev = t12.get("revenue")
    ni = t12.get("net_income")
    oi = t12.get("operating_income")
    da = t12.get("dep_amort")
    ebitda = oi + da if (oi is not None and da is not None) else None
    cfo, capex = t12.get("cfo"), t12.get("capex")
    fcf = cfo - capex if (cfo is not None and capex is not None) else None

    put("roa_ttm", pct(ni, avg_assets))
    put("roe_ttm", pct_pos(ni, avg_equity))
    put("net_margin_ttm", pct(ni, rev))
    put("operating_margin_ttm", pct(oi, rev))
    put("gross_margin_ttm", pct(t12.get("gross_profit"), rev))
    put("ebitda_margin_ttm", pct(ebitda, rev))
    put("fcf_margin_ttm", pct(fcf, rev))
    put("asset_turnover_ttm", div(rev, avg_assets))
    put("net_debt_to_ebitda_ttm", div(pit_net_debt, ebitda))
    put("interest_coverage_ttm", div(ebitda, t12.get("interest_expense")))
    return out


def _is_financial(sic: str | None) -> bool:
    """True for SIC 6000-6499 (depository, credit, securities, insurance).

    Real estate (6500+) is intentionally excluded -- REITs report FFO-style
    metrics and are handled as ordinary issuers here.
    """
    if not isinstance(sic, str) or not re.fullmatch(r"[0-9]{1,4}", sic.strip()):
        return False      # ASCII digits only: int() also reads '６０２２', '+6022', '6_022'
    code = int(sic.strip())
    return 6000 <= code <= 6499


def _num(values: dict, key: str) -> float | int | None:
    """Numeric reported value for ``key``, or None if absent/non-numeric.

    Integral values are returned as ``int`` so monetary aggregates that only add
    and subtract them (total debt, net debt, EBITDA, FCF) stay exact and serialize
    without a spurious ``.0``. Integers up to 2**53 are exact in float64 anyway, so
    this is about clean output, not lost precision -- a full Decimal conversion
    would add JSON-serialization friction for no accuracy gain. Ratios still divide,
    which yields float.
    """
    v = values.get(key)
    if v is None:
        return None
    val = v.get("value")
    if isinstance(val, bool):  # bool is an int subclass but never a financial value
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if val.is_integer() else val
    return None


def _src(values: dict, key: str) -> str | None:
    """The source XBRL tag that backed a curated value, if recorded."""
    v = values.get(key)
    return v.get("tag") if v else None


# Long-term-debt tags that are current-INCLUSIVE roll-ups: they already contain
# the current maturities of long-term debt, so the current tranche must NOT be
# added on top (doing so double-counts -> overstated leverage). US-GAAP
# LongTermDebt / LongTermDebtAndCapitalLeaseObligations and IFRS Borrowings.
_ROLLUP_LTD_TAGS: frozenset[str] = frozenset({
    "LongTermDebt", "LongTermDebtAndCapitalLeaseObligations", "Borrowings",
})
# The roll-up's OWN current tranche (a total current-debt line the roll-up already
# subsumes): US-GAAP DebtCurrent, IFRS CurrentBorrowings. When long_term_debt came
# from a roll-up, a short_term_debt resolving to one of these is NOT added again.
_ROLLUP_OWN_CURRENT_TAGS: frozenset[str] = frozenset({"DebtCurrent", "CurrentBorrowings"})

# E-I3 (parent-vs-consolidated equity base). The `equity` and `net_income` concepts
# are DEFINED on the parent-attributable base (owners of the parent). Both packs
# carry a consolidated-total fallback (`Equity` / `ProfitLoss`, incl. NCI) for filers
# that omit the parent-attributable tag. When the two sides resolve to DIFFERENT bases
# -- a parent numerator over a consolidated equity denominator (or vice-versa) -- and
# non-controlling interests are material, ROE / per-common-share book value would be a
# mixed-base number that is simply wrong. These sets let the engine tell which base a
# value resolved from, so it can gate the affected ratios (see compute_derived).
_PARENT_ATTRIB_TAGS: frozenset[str] = frozenset({
    "StockholdersEquity", "EquityAttributableToOwnersOfParent",   # equity (owners of parent)
    "NetIncomeLoss", "ProfitLossAttributableToOwnersOfParent",    # earnings (owners of parent)
    "NetIncomeLossAvailableToCommonStockholdersBasic",            # same, after preferred dividends
    "ProfitLossAttributableToOrdinaryEquityHoldersOfParentEntity",  # IFRS twin of the line above
})
_TOTAL_ATTRIB_TAGS: frozenset[str] = frozenset({
    "Equity",        # IFRS consolidated equity (incl. NCI)
    "ProfitLoss",    # consolidated profit (incl. NCI); us-gaap ProfitLoss is also the total
})
# NCI counts as "material" (not a rounding artifact) above 1% of the equity base --
# below that the parent/consolidated mix moves ROE by <1% and gating would drop good data.
_NCI_MATERIALITY = 0.01


def _attribution(tag: str | None) -> str | None:
    """'parent' | 'total' | None -- the attribution base of an equity/earnings tag."""
    if tag in _PARENT_ATTRIB_TAGS:
        return "parent"
    if tag in _TOTAL_ATTRIB_TAGS:
        return "total"
    return None


def _sector_relevant(is_financial: bool | None, key: str) -> bool | None:
    """Whether a derived metric is sector-relevant for this issuer (E-I4).

    Non-sector-sensitive metrics are always relevant. For the sector-sensitive block
    (bank/insurer-low-information metrics), a financial issuer -> False, a KNOWN
    non-financial issuer -> True, and an UNKNOWN sector (``is_financial is None`` --
    e.g. an EU/ESEF issuer whose industry is not yet derived; see the NACE note in
    ``eu/financials.py``) -> ``None``: we must not ASSERT a relevance we cannot back.
    (Previously ``None`` silently collapsed to ``True``, falsely flagging every EU
    bank/insurer metric as sector-relevant.)
    """
    if key not in SECTOR_SENSITIVE:
        return True
    if is_financial is None:
        return None
    return not is_financial


# Two debt builds this close are read as one figure, whatever their rounding or issuance costs.
SAME_DEBT_TOLERANCE = 0.02


def _largest(*amounts: float | int | None) -> float | int | None:
    return max((a for a in amounts if a is not None), default=None)


_CURRENT_DEBT_KEYS = ("lt_debt_current", "short_term_debt", "debt_current_total")


def _current_on_statement(values: dict[str, dict]) -> bool:
    return any(values.get(k, {}).get("on_statement") for k in _CURRENT_DEBT_KEYS)


def _current_debt(values: dict[str, dict]) -> tuple[float | int | None, float | int, bool]:
    """Current debt, the part of it beyond the current maturities of long-term debt, and whether
    the current maturities line (``lt_debt_current``) is the one counted.

    When the balance sheet shows current debt lines, only those count: a note's figure usually
    repeats them. Two lines of one value are one line under two tags, as filers change tags between
    filings. ``debt_current_total`` holds the separate lines, unless it is smaller than one of them
    and so cannot be their whole."""
    keys = _CURRENT_DEBT_KEYS
    maturities = _num(values, "lt_debt_current")
    on_statement = _current_on_statement(values)
    cur, st, whole = (_num(values, k) if not on_statement or values.get(k, {}).get("on_statement")
                      else None for k in keys)
    if cur is not None and cur == st:
        st = None
    if whole is not None and whole >= _largest(cur, st, 0):
        current, unknown_beyond, counted = whole, 0, False
    elif whole is not None:
        current, unknown_beyond = _largest(cur, st), st or 0
        counted = cur is not None and cur == current
    elif cur is None and st is None:
        return None, 0, False
    else:
        current, unknown_beyond, counted = (cur or 0) + (st or 0), st or 0, cur is not None
    return current, unknown_beyond if maturities is None else max(current - maturities, 0), counted


#: Debt tags whose amount holds finance (capital) lease liabilities (US-GAAP element definitions).
#: ``total_debt_incl_leases`` adds a finance-lease line only when the debt behind ``total_debt``
#: does not already hold it. The noncurrent and current tags hold their own part; the two totals
#: hold both. ``DebtCurrent`` is not listed: its scope varies by filer, so the current finance
#: lease is still added on top of it, as before.
LEASE_INCLUSIVE_NONCURRENT_TAGS: frozenset[str] = frozenset({"LongTermDebtAndCapitalLeaseObligations"})
LEASE_INCLUSIVE_CURRENT_TAGS: frozenset[str] = frozenset({"LongTermDebtAndCapitalLeaseObligationsCurrent"})
LEASE_INCLUSIVE_TOTAL_TAGS: frozenset[str] = frozenset({
    "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities", "DebtAndCapitalLeaseObligations",
})
_BOTH_LEASE_PARTS = frozenset({"noncurrent", "current"})


def _parts(holds: bool) -> frozenset[str]:
    return _BOTH_LEASE_PARTS if holds else frozenset()


#: Summed debt lines (``debt_components``) holding one of these tags take no current debt found
#: only in a note: a credit line on the face is usually the drawn line the note's short-term
#: borrowings describe (Manhattan Bridge FY2025: line of credit 17.6 m on the face, short-term
#: borrowings 6.2 m in a note), and a bank's other borrowings hold its short-term borrowings
#: (Western Alliance FY2025: 5,240 m on the face, 3,848 m of short-term borrowings in a note).
#: Adding the note's figure would count it twice. Current lines on the face are still added; a
#: zero sum (an undrawn line only) holds nothing, and a note figure larger than the whole sum
#: cannot be inside it.
SHORT_TERM_HOLDING_LINE_TAGS: frozenset[str] = frozenset({"LineOfCredit", "OtherBorrowings"})


def _total_debt_from_concepts(values: dict[str, dict]) -> tuple[float | int | None, frozenset[str]]:
    """Total debt where each concept has one meaning (the SEC dictionary): nothing to infer from a
    tag. The largest of the available builds, since a partial chain can only come out low: a
    noncurrent figure plus current debt; a total with current maturities plus the short-term debt
    beyond them; an all-in total. ``debt_components`` lines include current maturities. A total with
    current maturities that matches the first build is that same debt, short-term included, so
    nothing is added to it, even if a real short-term line under that tolerance is lost. None for a
    debt-free filer.

    Also the finance-lease parts (``noncurrent``, ``current``) the total holds, from the tags of
    the build that gave it (``LEASE_INCLUSIVE_*_TAGS``); a zero line holds nothing. Builds within ``SAME_DEBT_TOLERANCE`` of the
    total are that same debt, so a part held by any of them counts as held: under-counting the
    leases is the safe direction, counting them twice is not."""
    current, beyond, maturities_counted = _current_debt(values)
    ltd = _num(values, "long_term_debt")
    noncurrent = _largest(ltd, _num(values, "long_term_debt_lines"))
    with_current = None if noncurrent is None and current is None else (noncurrent or 0) + (current or 0)
    with_current_parts = frozenset(
        ({"noncurrent"} if ltd and ltd == noncurrent
         and _src(values, "long_term_debt") in LEASE_INCLUSIVE_NONCURRENT_TAGS else set())
        | ({"current"} if maturities_counted and _num(values, "lt_debt_current")
           and _src(values, "lt_debt_current") in LEASE_INCLUSIVE_CURRENT_TAGS else set()))
    incl_current = _num(values, "long_term_debt_incl_current")
    incl_parts = _parts(bool(incl_current)
                        and _src(values, "long_term_debt_incl_current") in LEASE_INCLUSIVE_TOTAL_TAGS)
    from_components = False
    if not noncurrent:
        components = _num(values, "debt_components")
        if components is not None and (incl_current is None or components > incl_current):
            incl_current, incl_parts = components, frozenset()   # balance-sheet lines: no leases
            from_components = True
    if (from_components and incl_current and beyond <= incl_current
            and not _current_on_statement(values)) and any(
            t in SHORT_TERM_HOLDING_LINE_TAGS
            for t in (_src(values, "debt_components") or "").split("+")):
        beyond = 0
    with_short_term = None if incl_current is None else incl_current + beyond
    if noncurrent and incl_current is not None and abs(incl_current - with_current) <= SAME_DEBT_TOLERANCE * with_current:
        with_short_term = incl_current
    debt_total = _num(values, "debt_total")
    builds = [(with_current, with_current_parts), (with_short_term, incl_parts),
              (debt_total, _parts(bool(debt_total)
                                  and _src(values, "debt_total") in LEASE_INCLUSIVE_TOTAL_TAGS))]
    total = _largest(*(amount for amount, _ in builds))
    if total is None:
        return None, frozenset()
    held = frozenset().union(*(parts for amount, parts in builds if amount is not None
                               and abs(total - amount) <= SAME_DEBT_TOLERANCE * abs(total)))
    return total, held


def _metric_unit(d: Derived, currency: str) -> str:
    """A point-in-time metric's unit: monetary units carry the issuer's reporting currency;
    ratios (%, x) and other units don't."""
    if d.unit == "USD":
        return currency
    if d.unit == "USD/shares":
        return f"{currency}/shares"
    return d.unit


def compute_derived(
    values: dict[str, dict], frequency: str = "annual", currency: str = "USD",
    is_financial: bool | None = False, debt_rule: str = "tags",
) -> dict[str, dict]:
    """Compute ratios/aggregates from reported concept ``values``.

    Each metric is emitted only when all of its required inputs are present, so
    a missing component is never silently treated as zero -- the exceptions are
    additive *components* (current debt, short-term investments, leases, ...)
    that default to 0 when untagged, which matches how filers report them.
    Margins, returns and the tax rate are expressed in percent; leverage,
    coverage and liquidity ratios as multiples (``x``). Returns are period-scoped
    (a quarterly summary's ROE is the quarter's, not annualised).

    ``frequency`` is the period's reporting frequency (``annual`` |
    ``quarterly`` | ``semi-annual``). Ratios that divide a balance-sheet *stock*
    (an instant, e.g. net debt or total assets) by an income/cash-flow *flow*
    over the period (``annual_only`` metrics) have no meaningful sub-annual value
    -- a quarterly net-debt/EBITDA would be ~4x the annual figure -- so they are
    emitted only for annual periods. (Computing a trailing-twelve-months variant
    would need the prior three quarters, which this single-period view lacks.)

    ``debt_rule`` selects how total debt is built: ``"concepts"`` on the SEC path, whose concepts
    each have one meaning; ``"tags"`` for the EU and register packs, whose chains still mix
    roll-ups and components and need the tag to tell them apart.
    """
    out: dict[str, dict] = {}

    def put(key: str, val: float | None) -> None:
        if val is None or (isinstance(val, float) and val != val):  # skip None/NaN
            return
        d = DERIVED_BY_KEY[key]
        if d.annual_only and frequency != "annual":  # stock/flow ratio: annual only
            return
        out[key] = {"value": val, "unit": _metric_unit(d, currency), "label": d.label,
                    "sector_relevant": _sector_relevant(is_financial, key)}

    def div(a: float | None, b: float | None) -> float | None:
        if a is None or b is None or b == 0:
            return None
        return a / b

    def pct(a: float | None, b: float | None) -> float | None:
        r = div(a, b)
        return r * 100 if r is not None else None

    def div_pos(a: float | None, b: float | None) -> float | None:
        # Like div, but a non-positive denominator is "not meaningful" -> None.
        if a is None or b is None or b <= 0:
            return None
        return a / b

    def pct_pos(a: float | None, b: float | None) -> float | None:
        r = div_pos(a, b)
        return r * 100 if r is not None else None

    def opt(key: str) -> float | int:  # additive component: missing -> 0
        return _num(values, key) or 0

    rev = _num(values, "revenue")
    oi = _num(values, "operating_income")
    ni = _num(values, "net_income")
    eq = _num(values, "equity")
    assets = _num(values, "assets")
    ac, lc = _num(values, "assets_current"), _num(values, "liabilities_current")
    cash = _num(values, "cash")
    # A filer reporting cash only bundled with short-term investments: same figure, nothing to add.
    cash_is_bundled = _src(values, "cash") == "CashCashEquivalentsAndShortTermInvestments"
    if cash is None and _num(values, "cash_and_st_investments") is not None:
        cash, cash_is_bundled = _num(values, "cash_and_st_investments"), True

    # E-I3: gate equity-attribution-mixed ratios when NCI is material. If `equity`
    # and `net_income` resolved from DIFFERENT attribution bases -- a parent-only
    # numerator over a consolidated (incl.-NCI) equity base, or vice-versa -- and
    # non-controlling interests are material, ROE and per-common-share book value
    # would be a mixed-base number that is simply wrong; gate them instead of
    # emitting it. With no material NCI (the common case, incl. every no-NCI
    # DK-ESEF filer whose `Equity` legitimately == parent equity) nothing changes.
    # (debt_to_equity is intentionally NOT gated: debt has no attribution, so
    # debt/equity is a well-defined ratio on whichever single equity base, not a mix.)
    nci = _num(values, "noncontrolling_interest")
    mixed_equity_base = (
        nci is not None and eq not in (None, 0)
        and abs(nci) > _NCI_MATERIALITY * abs(eq)
        and _attribution(_src(values, "equity")) is not None
        and _attribution(_src(values, "net_income")) is not None
        and _attribution(_src(values, "equity")) != _attribution(_src(values, "net_income"))
    )

    # Aggregates. total_debt is emitted whenever ANY debt component is present
    # (long-term, its current portion, or short-term), summed additively -- so a
    # commercial-paper / all-current-debt issuer gets its real total_debt =
    # short_term_debt, while a genuinely debt-free filer (no component) stays None.
    debt_keys = ("long_term_debt", "lt_debt_current", "short_term_debt")
    total_debt = None
    # Finance-lease parts already in total_debt. The SEC path only: the lease-inclusive tags are
    # US-GAAP, and the EU and register packs read IFRS or national taxonomies.
    leases_held: frozenset[str] = frozenset()
    if debt_rule == "concepts":
        total_debt, leases_held = _total_debt_from_concepts(values)
    elif any(_num(values, k) is not None for k in debt_keys):
        ltd_tag = _src(values, "long_term_debt")
        short_tag = _src(values, "short_term_debt")
        ltd = opt("long_term_debt")
        cur = opt("lt_debt_current")
        st = opt("short_term_debt")
        if ltd_tag in _ROLLUP_LTD_TAGS:
            # long_term_debt resolved from a current-INCLUSIVE roll-up (US-GAAP
            # LongTermDebt[AndCapitalLeaseObligations], IFRS Borrowings): its own
            # current maturities are already inside it. Never add lt_debt_current,
            # and add short_term_debt only when it is a genuinely separate
            # short-term borrowing (commercial paper, notes) -- NOT the roll-up's
            # own current tranche (DebtCurrent / CurrentBorrowings), which the
            # roll-up already contains. (Borrowings=1000 + CurrentBorrowings=300
            # with no NoncurrentBorrowings -> true total is 1000, not 1300.)
            cur = 0
            if short_tag in _ROLLUP_OWN_CURRENT_TAGS:
                # Accepted edge (NO-FALSE-DATA, K1): the current tag is the roll-up's
                # OWN tranche (us-gaap DebtCurrent / ifrs CurrentBorrowings), whose
                # maturities are already inside the LongTermDebt roll-up, so we zero it
                # to avoid a double-count. If a US-GAAP filer instead lumps GENUINE
                # short-term borrowings into DebtCurrent (rather than tagging them
                # CommercialPaper / ShortTermBorrowings / NotesPayableCurrent), those
                # are dropped here and total_debt slightly UNDER-counts. We accept the
                # under-count: understating leverage is the safe direction (the opposite
                # -- adding the roll-up's own current maturities on top -- would OVER-state).
                # Any ST borrowing tagged distinctly is still added; IFRS's explicit
                # Noncurrent/Current Borrowings split has no roll-up ambiguity -> exact.
                st = 0
        elif short_tag == "DebtCurrent":
            # Clean noncurrent-only LTD split + DebtCurrent (= current LTD + ST):
            # DebtCurrent already includes the current maturities of LTD, so don't
            # add lt_debt_current on top of it.
            cur = 0
        total_debt = ltd + cur + st
    put("total_debt", total_debt)

    lease_keys = ("finance_lease_current", "finance_lease_noncurrent",
                  "operating_lease_current", "operating_lease_noncurrent")
    leases = ((0 if "current" in leases_held else opt("finance_lease_current"))
              + (0 if "noncurrent" in leases_held else opt("finance_lease_noncurrent"))
              + opt("operating_lease_current") + opt("operating_lease_noncurrent"))
    # Emitted whenever a lease line is reported, even one total debt already holds.
    if total_debt is not None and any(opt(k) for k in lease_keys):
        put("total_debt_incl_leases", total_debt + leases)

    net_debt = None
    if total_debt is not None and cash is not None:
        sti = opt("short_term_investments")
        if cash_is_bundled:
            sti = 0  # the cash figure already includes short-term investments
        # Long-term marketable securities are a liquid offset to debt (Apple,
        # Microsoft, ...): excluding them overstates net debt / hides net cash.
        # But the generic us-gaap:LongTermInvestments fallback routinely bundles
        # illiquid equity-method / strategic holdings; netting those against debt
        # makes a levered industrial read net_debt ~ 0. So only genuinely
        # marketable long-term securities are offset -- the generic tag is not.
        lti = opt("long_term_investments")
        if _src(values, "long_term_investments") == "LongTermInvestments":
            lti = 0
        net_debt = total_debt - cash - sti - lti
    put("net_debt", net_debt)
    # Friendly mirror: positive = net cash, negative = net debt.
    put("net_cash", -net_debt if net_debt is not None else None)

    da = _num(values, "dep_amort")
    ebitda = oi + da if (oi is not None and da is not None) else None
    put("ebitda", ebitda)

    cfo, capex = _num(values, "cfo"), _num(values, "capex")
    fcf = cfo - capex if (cfo is not None and capex is not None) else None
    put("free_cash_flow", fcf)

    if ac is not None and lc is not None:
        put("working_capital", ac - lc)
    # Common-equity book value nets out preferred stock and intangibles.
    common_eq = (eq - opt("preferred_stock")) if eq is not None else None
    tbv = (common_eq - opt("goodwill") - opt("intangibles")) if common_eq is not None else None
    put("tangible_book_value", tbv)

    # Returns on capital: NOPAT / invested capital. Invested capital = total debt +
    # total equity (parent + NCI) -- the total-capital base, no cash netting (keeps
    # the ratio sane for cash-rich issuers). Tax rate clamped to [0,1] for NOPAT.
    pretax = _num(values, "pretax_income")
    if pretax is None:  # filers tagging only the geographic split (e.g. McDonald's)
        pd, pf = _num(values, "pretax_domestic"), _num(values, "pretax_foreign")
        if pd is not None and pf is not None:
            pretax = pd + pf
    inc_tax = _num(values, "income_tax")
    tax_rate = (inc_tax / pretax) if (inc_tax is not None and pretax is not None and pretax > 0) else None
    if tax_rate is not None:
        tax_rate = min(max(tax_rate, 0.0), 1.0)
    nopat = oi * (1 - tax_rate) if (oi is not None and tax_rate is not None) else None
    put("nopat", nopat)
    invested = None
    if total_debt is not None and eq is not None:
        invested = total_debt + eq + opt("noncontrolling_interest")
    put("invested_capital", invested)
    put("roic", pct_pos(nopat, invested))

    # Margins (%). Gross profit falls back to revenue - cost of revenue when the
    # filer reports cost but no explicit GrossProfit line.
    gp = _num(values, "gross_profit")
    if gp is None:
        cogs0 = _num(values, "cost_of_revenue")
        if rev is not None and cogs0 is not None:
            gp = rev - cogs0
    put("gross_margin", pct(gp, rev))
    put("operating_margin", pct(oi, rev))
    put("net_margin", pct(ni, rev))
    put("ebitda_margin", pct(ebitda, rev))
    put("fcf_margin", pct_pos(fcf, rev))  # guard negative revenue, allow negative FCF

    # Returns / tax (%). ROE is on COMMON equity: (net income - preferred dividends), once:
    # a filer without a NetIncomeLoss line gives the line that is already after them (Truist).
    ni_common = ni
    if ni is not None and _src(values, "net_income") != "NetIncomeLossAvailableToCommonStockholdersBasic":
        ni_common = ni - opt("preferred_dividends")
    put("roe", None if mixed_equity_base else pct_pos(ni_common, eq))
    put("roa", pct(ni, assets))
    put("effective_tax_rate", pct_pos(inc_tax, pretax))

    # Expense intensity & payout / quality (%)
    put("capex_intensity", pct(capex, rev))
    put("rnd_intensity", pct(_num(values, "rnd_expense"), rev))
    put("sga_ratio", pct(_num(values, "sga_expense"), rev))
    # Payout / conversion: suppress on non-positive denominators (a loss-year or
    # negative-FCF ratio reads as junk rather than "n.m.").
    put("dividend_payout", pct_pos(_num(values, "dividends_paid"), ni))
    put("total_payout", pct_pos(opt("dividends_paid") + opt("buybacks"), fcf))
    put("cash_conversion", pct_pos(fcf, ni))

    # Leverage / coverage (x)
    put("debt_to_equity", div_pos(total_debt, eq))
    put("debt_to_assets", div(total_debt, assets))
    put("net_debt_to_ebitda", div(net_debt, ebitda))
    put("interest_coverage", div(oi, _num(values, "interest_expense")))
    put("cfo_to_debt", div(cfo, total_debt))
    put("fcf_to_debt", div(fcf, total_debt))

    # Liquidity (x)
    put("current_ratio", div(ac, lc))
    if ac is not None:
        put("quick_ratio", div(ac - opt("inventory"), lc))
    if cash is not None:
        sti = 0 if cash_is_bundled else opt("short_term_investments")
        put("cash_ratio", div(cash + sti, lc))

    # Efficiency / per share
    put("asset_turnover", div(rev, assets))
    # Working-capital cycle (days). Annual-only: the /365 annualisation assumes a
    # full-year flow in the numerator's denominator.
    cogs = _num(values, "cost_of_revenue")
    dso = div(_num(values, "receivables"), rev / 365) if rev else None
    dio = div(_num(values, "inventory"), cogs / 365) if cogs else None
    dpo = div(_num(values, "payables"), cogs / 365) if cogs else None
    put("dso", dso)
    put("dio", dio)
    put("dpo", dpo)
    if dso is not None and dio is not None and dpo is not None:
        put("ccc", dso + dio - dpo)
    # Per-common-share book value is equity-denominated: gate it on the same mixed
    # NCI base as ROE -- off a consolidated (incl.-NCI) equity it overstates the
    # common holder's per-share stake.
    shares = _num(values, "shares_outstanding")
    put("book_value_per_share", None if mixed_equity_base else div(common_eq, shares))
    put("tangible_book_value_per_share", None if mixed_equity_base else div(tbv, shares))

    return out


@dataclass
class PeriodSummary:
    """Curated financials for one reporting period of one issuer.

    A period is identified by its own **period-end date** and **frequency** (NOT
    the reporting filing's fiscal-year/period, which also tags prior-year
    comparatives). ``publication_date`` is when the period was first reported;
    values use the latest-filed figure (restatements win).
    """

    period_end: date | None
    frequency: str                 # annual | quarterly | semi-annual
    publication_date: date | None  # earliest `filed`; SEC: of its flows, once the period ended
    sec_form: str                  # form of the first report (10-K / 10-Q / ...)
    accession: str
    company: str                   # point-in-time name
    company_current: str
    # key -> {"value", "unit", "label"}
    values: dict[str, dict] = field(default_factory=dict)
    currency: str = "USD"          # issuer's monetary reporting currency
    sic: str | None = None         # SEC SIC code (industry classification)
    # False = the issuer's sector is UNKNOWN (no industry classification available,
    # e.g. the EU/ESEF pillar), so is_financial resolves to None rather than a
    # (false) non-financial. Defaults True: an absent SIC in a SIC-carrying pillar
    # (SEC / registers) still means "not classified financial" (behavior unchanged).
    sector_known: bool = True
    ttm: dict[str, dict] = field(default_factory=dict)
    debt_rule: str = "tags"        # see compute_derived
    # Keys of ``ttm`` whose value moves or disappears without the derived quarters (spec 13 R3,
    # set by ``_attach_ttm`` when given the filed flow series; empty otherwise).
    ttm_from_derived: frozenset[str] = field(default_factory=frozenset)
    # TASK-63: keys of ``ttm`` whose value moves or disappears without the broad-definition flows
    # (set by ``_attach_ttm`` when given the narrow flow series; empty otherwise).
    ttm_from_broad: frozenset[str] = field(default_factory=frozenset)
    # TTM key -> the ambiguous quarters ``(concept, period_end)`` it needs (spec 14 §5.3): the key
    # is absent from ``ttm`` (a gap, never a pick) and would have a value with some candidate.
    ttm_ambiguous: dict[str, tuple[tuple[str, date], ...]] = field(default_factory=dict)
    # TASK-62: the concepts with a value for this period in another currency only (none in
    # ``currency``, the period's first-published one): left out of ``values``.
    currency_dropped: tuple[str, ...] = ()
    # TASK-62: the same period as the filer restated it in its latest presentation currency, when
    # the period was first published in another one; None otherwise. A summary of its own: its
    # ``currency``, ``values``, ``derived`` and ``ttm`` are the restated series', its
    # ``publication_date`` and ``accession`` those of the first filing carrying the restated
    # values. Never an FX conversion: a value the filer did not restate is absent.
    restated: "PeriodSummary | None" = None

    @property
    def is_financial(self) -> bool | None:
        # None = sector unknown (see `sector_known`); the engine then declines to
        # assert sector-relevance on the bank/insurer-sensitive derived metrics.
        if not self.sector_known:
            return None
        return _is_financial(self.sic)

    @property
    def fy(self) -> int | None:
        return self.period_end.year if self.period_end else None

    @property
    def period_label(self) -> str:
        end = self.period_end.isoformat() if self.period_end else "n/a"
        if self.frequency == "annual":
            return f"FY{self.fy} (ended {end})"
        if self.frequency == "semi-annual":
            return f"Half-year ended {end}"
        return f"Quarter ended {end}"

    @property
    def derived(self) -> dict[str, dict]:
        """Computed ratios/aggregates (total debt, EBITDA, leverage, ...)."""
        return compute_derived(self.values, self.frequency, self.currency,
                               self.is_financial, self.debt_rule)


def _to_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:  # pragma: no cover
        return None


def flatten_points(facts: dict) -> dict[str, list[dict]]:
    """Flatten companyfacts JSON to ``{tag: [point + unit/tag/label]}``."""
    out: dict[str, list[dict]] = {}
    namespaces = facts.get("facts", {})
    for ns in ("us-gaap", "dei", "ifrs-full"):
        for tag, body in namespaces.get(ns, {}).items():
            points: list[dict] = []
            for unit, arr in body.get("units", {}).items():
                for p in arr:
                    q = dict(p)
                    q["unit"] = unit
                    q["tag"] = tag
                    q["label"] = body.get("label") or tag
                    points.append(q)
            if points:
                out[tag] = points
    return out


def _points_by_priority(concept: Concept, flat: dict[str, list[dict]]) -> list[dict]:
    """All points across the concept's fallback tags, each carrying its tag's
    priority index (``_prio``).

    Filers switch tags across taxonomy vintages (e.g. Microsoft's cost of revenue
    moved from ``CostOfRevenue`` to ``CostOfGoodsAndServicesSold``; Alphabet's
    revenue from ``RevenueFromContractWithCustomerExcludingAssessedTax`` to
    ``Revenues``). The old first-tag-wins lookup returned the stale tag's points
    and dropped the recent period. Carrying priority lets per-period selection
    prefer the highest-priority tag that actually has a value for *that* period.
    """
    pts: list[dict] = []
    for prio, tag in enumerate(concept.tags):
        for p in flat.get(tag, []):
            q = dict(p)
            q["_prio"] = prio
            pts.append(q)
    return pts


def _choose(cands: list[dict]) -> dict:
    """Resolve one (period, concept): the highest-priority tag present for this
    period, then the latest-filed point within it (restatements win)."""
    best = min(p.get("_prio", 0) for p in cands)
    return _latest_filed([p for p in cands if p.get("_prio", 0) == best])


def reporting_currency(flat: dict[str, list[dict]]) -> str | None:
    """The issuer's dominant monetary currency (most frequent currency unit).

    A filer reports its monetary facts in a single functional currency, but the
    feed can also carry convenience translations (e.g. a USD value alongside the
    primary EUR one). Ties break towards USD. Returns None if there are no
    monetary facts at all.
    """
    counts: Counter[str] = Counter()
    for points in flat.values():
        for p in points:
            unit = p.get("unit", "")
            if _CURRENCY_RE.match(unit):
                counts[unit] += 1
    if not counts:
        return None
    return max(counts, key=lambda u: (counts[u], u == "USD"))


def _currency_filtered(points: list[dict], concept: Concept, currency: str | None) -> list[dict]:
    """Drop monetary points not in the issuer's reporting currency.

    A concept is monetary unless its unit is a share count or a per-share ratio.
    (Previously this was gated on ``unit == "USD"``, which excluded non-USD packs.)
    """
    is_monetary = concept.unit != "shares" and not concept.unit.endswith("/shares")
    if currency is None or not is_monetary:
        return points
    return [p for p in points if p.get("unit") == currency]


def _classify_frequency(days: int) -> str | None:
    """Map a duration (days) to a reporting frequency, or None if non-standard.

    52/53-week fiscal years land ~364–371 days. YTD cumulatives (6/9-month) are
    deliberately excluded for quarterly filers (handled by the caller)."""
    if 330 <= days <= 400:
        return "annual"
    if 160 <= days <= 200:
        return "semi-annual"
    if 80 <= days <= 100:
        return "quarterly"
    return None


def _latest_filed(points: list[dict]) -> dict:
    return max(points, key=lambda p: p.get("filed", ""))


def _classify_duration_days(days: int) -> str | None:
    """Bucket a duration length into 'quarterly' (~3m), 'ytd9' (~9m) or 'annual'."""
    if 80 <= days <= 100:
        return "quarterly"
    if 250 <= days <= 290:
        return "ytd9"
    if 330 <= days <= 400:
        return "annual"
    return None


def _build_flow_series(flat, currency, *, concepts_by_key=CONCEPTS_BY_KEY, ttm_keys=_TTM_FLOW_KEYS) -> FlowSeries:
    quarterly: dict[str, dict[date, float]] = {}
    annual: dict[str, dict[date, float]] = {}
    ytd9: dict[str, dict[date, float]] = {}
    buckets = {"quarterly": quarterly, "annual": annual, "ytd9": ytd9}
    starts: dict[str, dict[str, dict[date, date | None]]] = {"annual": {}, "ytd9": {}}
    for key in ttm_keys:
        concept = concepts_by_key.get(key)
        if concept is None:
            continue
        grouped: dict[tuple[str, date], list[dict]] = {}
        for p in _currency_filtered(_points_by_priority(concept, flat), concept, currency):
            end = _to_date(p.get("end"))
            start = _to_date(p.get("start"))
            if not end or not start:
                continue
            bucket = _classify_duration_days((end - start).days)
            if not bucket:
                continue
            grouped.setdefault((bucket, end), []).append(p)
        for (bucket, end), cands in grouped.items():
            chosen = _choose(cands)
            buckets[bucket].setdefault(key, {})[end] = chosen["val"]
            if bucket in starts:
                starts[bucket].setdefault(key, {})[end] = _to_date(chosen.get("start"))
    return FlowSeries(quarterly=quarterly, annual=annual, ytd9=ytd9,
                      annual_start=starts["annual"], ytd9_start=starts["ytd9"])


#: How an unreported fiscal-year-end quarter is rebuilt. ``ytd9`` (F1): FY - 9-month YTD.
#: ``sum_of_quarters``: FY - the three standalone quarters before it, for data without a 9-month
#: YTD band (the open-data-store now carries ytd9 too, fundamentals 3.1.0). Chantier
#: MCP-2 Q6: an off-spec rule, so a parameter. When both bands exist, it differs from ``ytd9``
#: only when a quarter was restated without its YTD, or by the rounding of the three quarters
#: (each rounded on its own, their sum can miss the reported YTD by a unit); it also gives a
#: value where ``ytd9`` has none (no 9-month band) and none where a standalone quarter is missing.
Q4_RULES = ("ytd9", "sum_of_quarters")
Q4Rule = Literal["ytd9", "sum_of_quarters"]


#: How far before its end ``sum_of_quarters`` looks for a Q4's three prior quarters.
_PRIOR_QUARTERS_DAYS = 300


def _check_q4_rule(q4_rule: str) -> None:
    if q4_rule not in Q4_RULES:
        raise ValueError(f"q4_rule must be one of {Q4_RULES}, got {q4_rule!r}")


def _standalone_quarter(
    series: FlowSeries, key: str, end: date, q4_rule: Q4Rule = "ytd9",
    blocked: Collection[tuple[str, date]] = (),
) -> float | None:
    """The ~3-month flow ending at ``end``; derive an unreported FY-end quarter. None for a
    ``blocked`` ``(key, end)``: an ambiguous quarter (spec 14 §5.3), neither looked up nor
    derived, whatever the rule; nor is a blocked quarter one of ``sum_of_quarters``' three."""
    _check_q4_rule(q4_rule)
    if (key, end) in blocked:
        return None
    direct = series.quarterly.get(key, {}).get(end)
    if direct is not None:
        return direct
    fy = series.annual.get(key, {}).get(end)
    if fy is None:
        return None
    if q4_rule == "ytd9":
        # The FY-end quarter (Q4) = FY total - the 9-month YTD of the same fiscal year, ending
        # 80-100 days before the FY end. Exactly one such 9M: use it, whatever its start (52/53-week
        # filers tag it a few days off the FY start: ConAgra 05-28 vs 05-30). Several: (1) exactly
        # one whose KNOWN start equals the KNOWN FY start (an unknown start never counts as
        # sharing); else (2) the agreement step, over the 9Ms sharing the FY start when two or
        # more do, else over all of them (Jacobs: two 9M, same start, FY start tagged apart): if
        # their Q4 agree within the D4 rounding tolerance, the earliest-ending one
        # (deterministic, no pick is made as the values agree); else None. Never "the latest".
        ytd9 = series.ytd9.get(key, {})
        fy_start = series.annual_start.get(key, {}).get(end)
        ytd9_start = series.ytd9_start.get(key, {})
        q3_ends = sorted(q3_end for q3_end in ytd9 if 80 <= (end - q3_end).days <= 100)
        if len(q3_ends) == 1:
            return fy - ytd9[q3_ends[0]]
        if len(q3_ends) > 1:
            shared = [q for q in q3_ends if fy_start is not None and ytd9_start.get(q) == fy_start]
            if len(shared) == 1:
                return fy - ytd9[shared[0]]
            pool = shared or q3_ends
            from .concepts.quarters import ROUNDING_UNITS, _rounding_unit  # lazy: no cycle
            q4s = [fy - ytd9[q] for q in pool]
            unit = _rounding_unit([fy, *(ytd9[q] for q in pool)])
            if max(q4s) - min(q4s) <= ROUNDING_UNITS * unit:
                return fy - ytd9[pool[0]]
        return None
    quarters = {q: v for q, v in series.quarterly.get(key, {}).items() if (key, q) not in blocked}
    prior = sorted(q for q in quarters if 0 < (end - q).days < _PRIOR_QUARTERS_DAYS)[-3:]
    if len(prior) != 3 or not 80 <= (end - prior[-1]).days <= 100:
        return None
    if any(not 80 <= (b - a).days <= 100 for a, b in zip(prior, prior[1:])):
        return None
    return fy - sum(quarters[q] for q in prior)


def _quarter_ends(series: FlowSeries) -> list[date]:
    """All quarter-boundary end dates (standalone quarters + FY ends), sorted."""
    ends: set[date] = set()
    for key in _TTM_FLOW_KEYS:
        ends.update(series.quarterly.get(key, {}))
        ends.update(series.annual.get(key, {}))
    return sorted(ends)


def _ttm_window(series: FlowSeries, end: date) -> list[date] | None:
    """The four quarter ends a quarterly TTM ending at ``end`` sums, or None (``end`` not a
    quarter boundary, fewer than four, or a gap of more than ~one quarter between steps)."""
    ends = _quarter_ends(series)
    if end not in ends:
        return None
    idx = ends.index(end)
    if idx < 3:
        return None
    window = ends[idx - 3:idx + 1]
    for earlier, later in zip(window, window[1:]):
        if not (80 <= (later - earlier).days <= 100):
            return None
    return window


def _ttm_flow(
    series: FlowSeries, key: str, end: date, frequency: str, q4_rule: Q4Rule = "ytd9",
    blocked: Collection[tuple[str, date]] = (),
) -> float | None:
    """Trailing-twelve-month sum of ``key`` ending at ``end``.

    Annual periods use the fiscal-year value directly; quarterly periods sum the
    four trailing standalone quarters (deriving the FY-end quarter when needed).
    Returns None if any of the four quarters cannot be resolved or is ``blocked``.
    """
    _check_q4_rule(q4_rule)
    if frequency == "annual":
        return series.annual.get(key, {}).get(end)
    window = _ttm_window(series, end)
    if window is None:
        return None
    total = 0.0
    for q_end in window:
        v = _standalone_quarter(series, key, q_end, q4_rule, blocked)
        if v is None:
            return None
        total += v
    return total


def summaries_from_flat(
    flat: dict[str, list[dict]], *, concepts: tuple[Concept, ...],
    company: str, company_current: str, name_for_date=None,
    since_year: int | None = None, until_year: int | None = None,
    sic: str | None = None, sector_known: bool = True,
) -> list[PeriodSummary]:
    """Group curated concepts into one summary per reporting period, from a
    pre-flattened ``{tag: [points]}`` dict and an injectable concept pack.

    ``sector_known=False`` marks the issuer's industry as unknown (no SIC/NACE
    available, e.g. the EU/ESEF pillar) so ``is_financial`` resolves to None."""
    cbk = {c.key: c for c in concepts}
    currency = reporting_currency(flat)
    duration: dict[tuple[date, str], dict[str, list[dict]]] = {}
    instant: dict[date, dict[str, list[dict]]] = {}
    freqs_seen: set[str] = set()
    for concept in concepts:
        for p in _currency_filtered(_points_by_priority(concept, flat), concept, currency):
            end = _to_date(p.get("end"))
            if not end:
                continue
            if concept.instant:
                instant.setdefault(end, {}).setdefault(concept.key, []).append(p)
            else:
                start = _to_date(p.get("start"))
                if not start:
                    continue
                freq = _classify_frequency((end - start).days)
                if not freq:
                    continue
                freqs_seen.add(freq)
                duration.setdefault((end, freq), {}).setdefault(concept.key, []).append(p)
    allowed = {"annual"}
    if "quarterly" in freqs_seen:
        allowed.add("quarterly")
    elif "semi-annual" in freqs_seen:
        allowed.add("semi-annual")
    summaries: list[PeriodSummary] = []
    for (end, freq), per_concept in duration.items():
        if freq not in allowed:
            continue
        if since_year is not None and end.year < since_year:
            continue
        if until_year is not None and end.year > until_year:
            continue
        values: dict[str, dict] = {}
        all_points: list[dict] = []
        for key, cands in per_concept.items():
            chosen = _choose(cands)
            values[key] = {"value": chosen["val"], "unit": chosen.get("unit", cbk[key].unit),
                           "label": cbk[key].label, "tag": chosen.get("tag")}
            all_points.extend(cands)
        for key, cands in instant.get(end, {}).items():
            chosen = _choose(cands)
            values[key] = {"value": chosen["val"], "unit": chosen.get("unit", cbk[key].unit),
                           "label": cbk[key].label, "tag": chosen.get("tag")}
            all_points.extend(cands)
        if not values:
            continue
        first = min(all_points, key=lambda p: p.get("filed", ""))
        pub = _to_date(first.get("filed"))
        pit = name_for_date(pub) if (name_for_date and pub) else company
        summaries.append(PeriodSummary(
            period_end=end, frequency=freq, publication_date=pub,
            sec_form=first.get("form") or "XBRL",
            accession=first.get("accn") or f"XBRL-{end.isoformat()}-{freq}",
            company=pit or company, company_current=company_current, values=values,
            currency=currency or "USD", sic=sic, sector_known=sector_known,
        ))
    summaries.sort(key=lambda s: (s.period_end or date.min, s.frequency), reverse=True)
    return summaries


def build_period_summaries(facts: dict, *, company: str, company_current: str, name_for_date=None,
                           since_year: int | None = None, until_year: int | None = None,
                           sic: str | None = None, statements=()) -> list[PeriodSummary]:
    """SEC entry point; see :func:`company_corpus.concepts.summaries.build_summaries`."""
    from .concepts.summaries import build_summaries

    return build_summaries(facts, company=company, company_current=company_current,
                           name_for_date=name_for_date, since_year=since_year,
                           until_year=until_year, sic=sic, statements=statements)


def _prior_year(by_end: dict[tuple[str, date], "PeriodSummary"], freq: str,
                end: date) -> "PeriodSummary | None":
    """The same-frequency summary ending ~one year before ``end`` (345-385 days)."""
    for (f, e), s in by_end.items():
        if f == freq and 345 <= (end - e).days <= 385:
            return s
    return None


def _flows_read(ttm_keys) -> dict[str, frozenset[str]]:
    """TTM metric key -> the flow keys (of ``ttm_keys``) it reads: those without which
    :func:`compute_ttm_derived` gives no value for it, all other inputs present."""
    def metrics(t12: dict) -> set[str]:
        return set(compute_ttm_derived(t12=t12, avg_assets=1.0, avg_equity=1.0,
                                       pit_net_debt=1.0))

    full = {k: 1.0 for k in ttm_keys}
    return {m: frozenset(k for k in ttm_keys if m not in metrics({**full, k: None}))
            for m in metrics(full)}


def _ttm_gaps(series: FlowSeries, s: "PeriodSummary", ttm: dict[str, dict], ttm_from,
              ambiguous: Mapping[tuple[str, date], Sequence[float]],
              reads: dict[str, frozenset[str]],
              q4_rule: Q4Rule = "ytd9") -> dict[str, tuple[tuple[str, date], ...]]:
    """The TTM keys of ``s`` left without a value that rest on ambiguous quarters (spec 14 §5.3).

    The ambiguous ``(concept, end)`` tried for a key are those of the flows it reads in its
    window (under ``sum_of_quarters`` also in the 300 days before it: a FY-end quarter of the
    window is FY minus its three prior quarters). A key is marked when some combination of their
    candidates, inserted in the quarterly flows, gives it a value: it then holds those of them
    the value cannot do without (re-blocking one, the others kept at that combination, loses
    it), all of them when none can be isolated, so a mark is never empty. Past
    :data:`MAX_COMBINATIONS` combinations a key is marked without trying, with all of them.
    Only a non-annual summary is passed: annual TTM reads the fiscal year, never a quarter."""
    out: dict[str, tuple[tuple[str, date], ...]] = {}
    for key, flows in reads.items():
        if key in ttm:
            continue
        mine = [pair for pair in ambiguous if pair[0] in flows]
        if not mine:
            continue
        # the window as it would be with those quarters present (their ends then exist)
        shape = {c: dict(v) for c, v in series.quarterly.items()}
        for concept, end in mine:
            shape.setdefault(concept, {})[end] = ambiguous[(concept, end)][0]
        window = _ttm_window(FlowSeries(shape, series.annual, series.ytd9), s.period_end)
        if window is None:
            continue
        lookback = window[0] - timedelta(days=_PRIOR_QUARTERS_DAYS)
        pairs = sorted(pair for pair in mine if pair[1] in window or (
            q4_rule == "sum_of_quarters" and lookback < pair[1] < window[0]))
        if not pairs:
            continue
        if math.prod(len(ambiguous[pair]) for pair in pairs) > MAX_COMBINATIONS:
            out[key] = tuple(pairs)
            continue
        blocked = frozenset(ambiguous) - set(pairs)
        for values in itertools.product(*(ambiguous[pair] for pair in pairs)):
            quarterly = {c: dict(v) for c, v in series.quarterly.items()}
            for (concept, end), value in zip(pairs, values):
                quarterly.setdefault(concept, {})[end] = value
            trial = FlowSeries(quarterly, series.annual, series.ytd9, series.annual_start,
                               series.ytd9_start)
            if key in ttm_from(trial, blocked):
                out[key] = (tuple(p for p in pairs if key not in ttm_from(trial, blocked | {p}))
                            or tuple(pairs))  # none can be isolated: all of them
                break
    return out


def _attach_ttm(series: FlowSeries, summaries, *, ttm_keys, q4_rule: Q4Rule = "ytd9",
                filed_series: FlowSeries | None = None,
                ambiguous: Mapping[tuple[str, date], Sequence[float]] | None = None,
                narrow_series: FlowSeries | None = None) -> None:
    """TTM metrics on each summary from ``series``. With ``filed_series`` (the same flows without
    the derived quarters), ``ttm_from_derived`` holds the TTM keys whose value moves or
    disappears without them (spec 13 R3, the definition of ``metrics_from_derived``); without
    it, the marks stay empty. With ``narrow_series`` (the flows without the broad-definition
    ones, TASK-63), ``ttm_from_broad`` holds the TTM keys whose value moves or disappears
    without them, by the same definition.

    ``ambiguous`` maps each ambiguous quarter ``(concept, period_end)`` to its candidate values
    (spec 14 §5.3). Such a quarter is blocked in every series: no TTM reads it, directly or as
    FY - 9M. A TTM key that would have a value with some candidate goes to ``ttm_ambiguous``
    (see :func:`_ttm_gaps`), with no value in ``ttm``."""
    _check_q4_rule(q4_rule)
    ambiguous = dict(ambiguous or {})
    blocked_all = frozenset(ambiguous)
    reads = _flows_read(ttm_keys)
    by_end = {(s.frequency, s.period_end): s for s in summaries if s.period_end}
    for s in summaries:
        if not s.period_end:
            continue
        prior = _prior_year(by_end, s.frequency, s.period_end)

        def avg(key: str, _s=s, _prior=prior) -> float | None:
            cur = _num(_s.values, key)
            old = _num(_prior.values, key) if _prior else None
            return (cur + old) / 2 if (cur is not None and old is not None) else None

        pit_net_debt = s.derived.get("net_debt", {}).get("value")

        def ratios(t12: dict, _s=s, _avg=avg, _net_debt=pit_net_debt) -> dict[str, dict]:
            return compute_ttm_derived(
                t12=t12, avg_assets=_avg("assets"), avg_equity=_avg("equity"),
                pit_net_debt=_net_debt, is_financial=_s.is_financial)

        def ttm_from(flows: FlowSeries, blocked: Collection[tuple[str, date]] = blocked_all,
                     _s=s, _ratios=ratios) -> dict[str, dict]:
            return _ratios({k: _ttm_flow(flows, k, _s.period_end, _s.frequency, q4_rule, blocked)
                            for k in ttm_keys})

        s.ttm = ttm_from(series)
        s.ttm_ambiguous = {}
        if ambiguous and s.frequency != "annual":
            # Metrics that cannot have a value whatever the flows (a missing average balance or
            # net debt) are absent for another reason: never a gap, even past the bound.
            possible = ratios(dict.fromkeys(ttm_keys, 1.0))
            s.ttm_ambiguous = _ttm_gaps(series, s, s.ttm, ttm_from, ambiguous,
                                        {m: f for m, f in reads.items() if m in possible},
                                        q4_rule)
        if filed_series is not None:
            filed = ttm_from(filed_series)
            s.ttm_from_derived = frozenset(
                k for k, m in s.ttm.items()
                if k not in filed or filed[k].get("value") != m.get("value"))
        if narrow_series is not None:
            narrow = ttm_from(narrow_series)
            s.ttm_from_broad = frozenset(
                k for k, m in s.ttm.items()
                if k not in narrow or narrow[k].get("value") != m.get("value"))


def attach_ttm_from_flat(flat, summaries, *, concepts_by_key, ttm_keys=_TTM_FLOW_KEYS) -> None:
    currency = reporting_currency(flat)
    series = _build_flow_series(flat, currency, concepts_by_key=concepts_by_key, ttm_keys=ttm_keys)
    _attach_ttm(series, summaries, ttm_keys=ttm_keys)


def attach_ttm_metrics(facts: dict, summaries: list[PeriodSummary], *, statements=()) -> None:
    """SEC entry point; see :func:`company_corpus.concepts.summaries.attach_ttm`."""
    from .concepts.summaries import attach_ttm

    attach_ttm(facts, summaries, statements=statements)


def _fmt(value, unit: str) -> str:
    if not isinstance(value, (int, float)):
        return html.escape(str(value))
    if unit.endswith("/shares"):  # any currency per share, e.g. USD/shares, EUR/shares
        return f"{value:,.2f}"
    if unit == "shares":
        return f"{value:,.0f}"
    if unit == "%":
        return f"{value:,.1f}%"
    if unit == "x":
        return f"{value:,.2f}x"
    if unit == "days":
        return f"{value:,.1f} days"
    return f"{value:,.0f}"  # monetary (whole units of the reporting currency)


#: The ``derived`` marker of a metric row (``rows_from_base``) whose value rests on a derived
#: quarter (see ``concepts.quarters.metrics_from_derived``).
DERIVED_INPUT = "derived input"
#: What a reader is told wherever a derived value is shown next to filed ones.
DERIVED_NOTE = "derived values are computed from filed year-to-date values"


def _metric_table(items, caption: str) -> str:
    rows = "\n".join(
        f"<tr><td>{html.escape(v['label'])}</td>"
        f"<td style='text-align:right'>{_fmt(v['value'], v['unit'])}"
        f"{html.escape(_derived_suffix(v))}"
        f"{' (broad definition)' if v.get('broad_definition') else ''}</td>"
        f"<td>{html.escape(v['unit'])}</td></tr>"
        for v in items
    )
    return (
        f"<h2>{html.escape(caption)}</h2>"
        f"<table border='1' cellpadding='4' cellspacing='0'>"
        f"<thead><tr><th>Metric</th><th>Value</th><th>Unit</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _derived_suffix(v: dict) -> str:
    """`` (derived: <formula>)`` after a derived value, `` (from derived values)`` after a metric
    resting on one, nothing after a filed value."""
    formula = v.get("derived")
    if formula is None:
        return ""
    return " (from derived values)" if formula == DERIVED_INPUT else f" (derived: {formula})"


def _metric_marks(summary: PeriodSummary) -> frozenset[str]:
    from .concepts.quarters import metrics_from_derived  # concepts imports this module

    return metrics_from_derived(summary)


def _broad_marks(summary: PeriodSummary) -> frozenset[str]:
    from .concepts.quarters import metrics_from_broad  # concepts imports this module

    return metrics_from_broad(summary)


def render_summary_html(summary: PeriodSummary) -> str:
    """Render a period summary as a small standalone HTML document.

    Two tables: the *reported* line items and the *derived* metrics (total debt,
    EBITDA, leverage and other ratios computed from them). A derived quarter's value
    (chantier 12) shows its formula, e.g. ``14,276,000,000 (derived: FY - 9M)``, a metric
    resting on one ``(from derived values)``, and the caption then says that derived values are
    computed from filed year-to-date values: never presented as reported. A broad-definition
    value (TASK-63), or a metric resting on one, shows ``(broad definition)``.
    """
    pub = summary.publication_date.isoformat() if summary.publication_date else "n/a"
    end = summary.period_end.isoformat() if summary.period_end else "n/a"
    title = f"{summary.company} — {summary.period_label} financial summary"
    any_derived = any(v.get("derived") is not None for v in summary.values.values())
    reported = _metric_table(
        summary.values.values(),
        f"Reported figures ({DERIVED_NOTE})" if any_derived else "Reported figures")
    derived = summary.derived
    marks, broad = _metric_marks(summary), _broad_marks(summary)
    derived_tbl = (
        _metric_table(
            ({**derived[k], "derived": DERIVED_INPUT if k in marks else None,
              "broad_definition": k in broad}
             for k in DERIVED_BY_KEY if k in derived),
            "Derived metrics (computed)",
        )
        if derived else ""
    )
    ttm_marks = summary.ttm_from_derived
    ttm_tbl = (
        _metric_table(
            ({**summary.ttm[k], "derived": DERIVED_INPUT if k in ttm_marks else None,
              "broad_definition": k in summary.ttm_from_broad}
             for k in DERIVED_TTM_BY_KEY if k in summary.ttm),
            "Trailing-twelve-month metrics (Bloomberg-style)",
        )
        if summary.ttm else ""
    )
    restated = _restated_html(summary.restated) if summary.restated is not None else ""
    dropped = (f"<p>Only filed in another currency than {html.escape(summary.currency)}, left "
               f"out: {html.escape(', '.join(summary.currency_dropped))}</p>"
               if summary.currency_dropped else "")
    return (
        f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title></head>"
        f"<body><h1>{html.escape(title)}</h1>"
        f"<p>Issuer: {html.escape(summary.company)} "
        f"(current: {html.escape(summary.company_current)})<br>"
        f"Period: {html.escape(summary.period_label)} ({summary.frequency}), ending {end}<br>"
        f"<b>Publication date (filed): {pub}</b><br>"
        f"Source form: {html.escape(summary.sec_form)} — accession {html.escape(summary.accession)}<br>"
        f"Data: SEC XBRL company facts</p>"
        f"{reported}{dropped}{derived_tbl}{ttm_tbl}{restated}</body></html>"
    )


def _restated_html(r: PeriodSummary) -> str:
    """TASK-62: the period as the filer restated it in its latest presentation currency."""
    pub = r.publication_date.isoformat() if r.publication_date else "n/a"
    cur = html.escape(r.currency)
    parts = [_metric_table(r.values.values(), f"Restated by the filer in {r.currency}"),
             f"<p>The filer's own figures for this period in {cur}, first filed {pub} "
             f"(accession {html.escape(r.accession)}); not a currency conversion.</p>"]
    derived, broad = r.derived, _broad_marks(r)
    if derived:
        parts.append(_metric_table(({**derived[k], "broad_definition": k in broad}
                                    for k in DERIVED_BY_KEY if k in derived),
                                   f"Derived metrics in {cur} (computed)"))
    if r.ttm:
        parts.append(_metric_table(({**r.ttm[k], "broad_definition": k in r.ttm_from_broad}
                                    for k in DERIVED_TTM_BY_KEY if k in r.ttm),
                                   f"Trailing-twelve-month metrics in {cur}"))
    return "".join(parts)


def rows_from_base(base: dict, summary: PeriodSummary) -> list[dict]:
    """Flatten a summary into reported/derived/derived_ttm rows on top of ``base``
    (the canonical identity + provenance + period columns), shared by all three
    pillars (SEC, EU/ESEF, registers).

    M1: reported-row labels are backfilled from the shared :data:`CONCEPT_LABELS`
    registry (keyed by concept key), so every pillar agrees on one human label per
    concept regardless of what its mapper stored — a register row for ``revenue``
    gets ``"Revenue"``, not the machine key. Derived / TTM labels are engine-supplied
    and pass through unchanged.

    Reported rows carry ``derived`` (a derived quarter's formula, else None); derived-metric rows
    carry ``derived`` = :data:`DERIVED_INPUT` when the metric rests on a derived quarter (spec
    rule 8, ``metrics_from_derived``), else None. TTM rows carry ``derived`` = :data:`DERIVED_INPUT`
    when their value moves or disappears without the derived Q2/Q3 of their window (spec 13 R3,
    ``PeriodSummary.ttm_from_derived``), else None. Every row carries ``broad_definition``
    (TASK-63): a reported value from a line broader than its concept, or a metric / TTM value
    that moves or disappears without such values (``metrics_from_broad``,
    ``PeriodSummary.ttm_from_broad``)."""
    rows = [{**base, "kind": "reported", "concept": key,
             "label": CONCEPT_LABELS.get(key) or v.get("label") or key,
             "value": v["value"], "unit": v["unit"], "tag": v.get("tag"),
             "derived": v.get("derived"), "broad_definition": bool(v.get("broad_definition"))}
            for key, v in summary.values.items()]
    marks, broad = _metric_marks(summary), _broad_marks(summary)
    rows += [{**base, "kind": "derived", "concept": key, "label": v["label"],
              "value": v["value"], "unit": v["unit"],
              "sector_relevant": v.get("sector_relevant", True),
              "derived": DERIVED_INPUT if key in marks else None,
              "broad_definition": key in broad}
             for key, v in summary.derived.items()]
    ttm_broad = getattr(summary, "ttm_from_broad", frozenset())
    rows += [{**base, "kind": "derived_ttm", "concept": key, "label": v["label"],
              "value": v["value"], "unit": v["unit"],
              "sector_relevant": v.get("sector_relevant", True),
              "derived": DERIVED_INPUT if key in summary.ttm_from_derived else None,
              "broad_definition": key in ttm_broad}
             for key, v in summary.ttm.items()]
    r = summary.restated
    if r is not None:
        # TASK-62: the filer's own restated figures in its latest presentation currency, with
        # their own currency, first filing and date; never an FX conversion
        rbase = {**base, "currency": r.currency, "accession": r.accession,
                 "publication_date": r.publication_date.isoformat() if r.publication_date else None}
        if "form" in base:
            rbase["form"] = r.sec_form
        # TASK-178: the block's own SIC (as of its first filing), so a row's sector columns
        # agree with its sector_relevant flags
        for key, value in (("sic", r.sic), ("is_financial", r.is_financial)):
            if key in base:
                rbase[key] = value
        for row in rows_from_base(rbase, dataclasses.replace(r, restated=None)):
            row["kind"] = {"reported": "restated", "derived": "restated_derived",
                           "derived_ttm": "restated_ttm"}[row["kind"]]
            rows.append(row)
    return rows


# The leverage-derived rows whose economic meaning depends on the register's debt
# definition. BE / LU / DK-ESEF map real financial *borrowings*; NO / UK / EE /
# DK-FSA map *total liabilities* as a gearing proxy. The engine computes these four
# identically, so without an explicit tag a `d2e < 1` screen would blend true
# leverage with a payables-inflated proxy. Only these four are stamped -- never the
# asset / equity rows they divide.
LEVERAGE_BASIS_CONCEPTS: frozenset[str] = frozenset(
    {"total_debt", "debt_to_equity", "net_debt", "debt_to_assets"}
)


def stamp_leverage_basis(rows: list[dict], leverage_basis: str | None) -> list[dict]:
    """Stamp ``leverage_basis`` onto the leverage-derived rows, in place.

    ``leverage_basis`` is ``"borrowings"`` (real financial debt) or
    ``"total_liabilities"`` (a gearing proxy). ``None`` -- the SEC and EU/ESEF
    pillars, or any caller that does not distinguish -- is a no-op: the field
    stays absent, so existing rows and their consumers are byte-for-byte
    unchanged. Only the four keys in :data:`LEVERAGE_BASIS_CONCEPTS` are stamped,
    and only on ``kind == "derived"`` rows (never the reported line items or the
    asset / equity rows the ratios divide). Returns ``rows`` for convenience.
    """
    if leverage_basis is None:
        return rows
    for row in rows:
        if (row.get("kind") == "derived"
                and row.get("concept") in LEVERAGE_BASIS_CONCEPTS):
            row["leverage_basis"] = leverage_basis
    return rows


# ARCH-C1: the ONE canonical identity + provenance + period frame that every
# financial row carries, filled identically by all three pillars (SEC, EU/ESEF,
# registers). Before this, each pillar built its own divergent dict (issuer id was
# cik|lei|entity_id; provenance was sec_form+accession | doc_type+source | source;
# country only on registers; is_financial bool|None|absent). Now there is one
# vocabulary. The row BODY (kind/concept/value/unit/tag/label) is added on top by
# :func:`rows_from_base`.
ROW_BASE_KEYS: tuple[str, ...] = (
    # identity
    "entity_id", "id_scheme", "lei", "country",
    # period
    "currency", "period_end", "fy", "frequency", "publication_date",
    # provenance
    "source", "form", "accession",
    # nullable qualifiers
    "sic", "is_financial", "basis",
)


def make_row_base(
    summary: PeriodSummary, *,
    entity_id: str, id_scheme: str | None, lei: str | None, country: str | None,
    source: str, form: str | None, accession: str | None,
    sic: str | None = None, is_financial: bool | None = None,
    basis: str | None = None,
) -> dict:
    """Build the canonical RowBase — the identity/provenance/period columns shared by
    every financial row across all three pillars (ARCH-C1).

    Identity: ``entity_id`` is the pillar's primary id (SEC = CIK, EU = LEI, register
    = national number); ``id_scheme`` names what it is (``cik`` / ``lei`` / ``orgnr``
    / ``kbo`` / …); ``lei`` is populated wherever known; ``country`` is always carried.
    Period: ``currency`` / ``period_end`` / ``fy`` / ``frequency`` /
    ``publication_date`` — all read from the summary, so ``frequency`` is ALWAYS the
    period's own frequency (never hardcoded). Provenance: ``source`` (``sec`` /
    ``esef`` / ``brreg`` / …), ``form`` (SEC form / ESEF doc_type / None), ``accession``.
    Qualifiers: ``sic`` (SEC only, else None), ``is_financial`` (bool where the sector
    is known, else None), ``basis`` (register ``company`` / ``consolidated``, else None).
    """
    return {
        "entity_id": entity_id,
        "id_scheme": id_scheme,
        "lei": lei,
        "country": country,
        "currency": summary.currency,
        "period_end": summary.period_end.isoformat() if summary.period_end else None,
        "fy": summary.fy,
        "frequency": summary.frequency,
        "publication_date": (summary.publication_date.isoformat()
                             if summary.publication_date else None),
        "source": source,
        "form": form,
        "accession": accession,
        "sic": sic,
        "is_financial": is_financial,
        "basis": basis,
    }


def normalized_rows(cik: str, summary: PeriodSummary) -> list[dict]:
    """SEC rows on the canonical RowBase: entity_id = CIK (id_scheme ``cik``),
    country ``US``, source ``sec``, form = the filing form (10-K / 10-Q / …)."""
    base = make_row_base(
        summary, entity_id=cik, id_scheme="cik", lei=None, country="US",
        source="sec", form=summary.sec_form, accession=summary.accession,
        sic=summary.sic, is_financial=summary.is_financial, basis=None)
    return rows_from_base(base, summary)
