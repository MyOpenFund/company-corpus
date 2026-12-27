# Financials — curated XBRL concepts, derived metrics & TTM ratios

`company_corpus/financials.py` distils the SEC `companyfacts` XBRL feed into one
**summary per actual reporting period** (annual / quarterly / semi-annual), each
carrying up to 71 curated line items (the concept dictionary), a block of **derived metrics** (single-period),
and a block of **trailing-twelve-month (TTM)** ratios aligned with Bloomberg's
methodology. The full raw JSON is kept separately for exhaustivity.

This document is the reference for what is computed and how. The definitions are
verified against the FASB/SEC US-GAAP XBRL taxonomy and, for the TTM ratios,
against Bloomberg's published quarterly figures.

## Period model

A period is keyed by its **own period-end + frequency** (derived from each fact's
`start`/`end`), so prior-year comparatives carried inside a filing land in their
own period rather than the report's fiscal year. Duration facts (income, cash flow)
define the periods; instant facts (balance sheet) attach by matching end date.
Restatements resolve to the latest `filed`; `publication_date` is the earliest
`filed` for the period, on the SEC path among filings made once the period had ended: a filing
can already hold a fact about a later period, such as a declared dividend. Since 0.3.1 the
period's flows (duration facts, derived quarters included) date it; its balances (instants) only
when no flow was filed once it had ended. An interim report repeating the year-end balance sheet
then no longer dates the year before its annual report. The store reader without vintages still
dates by every selected row, balances included, so its date can be early as well as late. A
period only seen before it ended has no SEC summary. Each value also records its source XBRL **tag** as
provenance.

**Per-period tag resolution.** On the SEC path the value of a concept for a period follows the
selection described in "How a concept gets its value" below: the candidates are the latest known
value of each tag, ranked by position on the statements, then latest filing, then dictionary order.
The tag order alone no longer decides. On the EU and register paths a concept's value still comes
from the **highest-priority fallback tag that actually has a value for that period**, then the
latest-filed point within it. Filers switch tags across taxonomy vintages
(e.g. Microsoft's cost of revenue moved `CostOfRevenue` → `CostOfGoodsAndServicesSold`;
Alphabet's revenue `RevenueFromContractWithCustomerExcludingAssessedTax` → `Revenues`);
a first-tag-wins lookup would return the stale tag and silently drop the recent
period, so every path resolves per period.

Each filing's monetary facts keep only that filing's reporting currency (the vote over its
money facts, checked by its balance-sheet totals), so a convenience translation (e.g. a USD value
alongside a primary EUR one) never gets summed or divided as if it were the functional currency.
On the EU and register paths the issuer's dominant currency still filters the facts.

### Currency per period, and the restated block (SEC, dictionary 3.0.0)

A filer that changes presentation currency (Diageo: GBP 20-Fs to FY2023, USD from the FY2024
20-F) files its older periods again in the new currency, as comparatives. Both are kept, never
mixed, and nothing is converted:

- **Published currency of a period**: the currency of the first filing, in dating order, that
  carries the period's flows in a settled currency (its balances when no flow carries money).
  Each period's `values` are in it: every concept takes its latest vintage *in that currency*. A
  restatement in the same currency still wins; a translation into the new presentation currency
  does not. A concept with a value only in another currency is left out and listed in
  `currency_dropped`. Share counts belong to every currency.
- **Latest currency of the issuer**: the published currency of its most recent period.
- **`restated`**: a period first published in another currency than the latest one carries a
  second summary, the same period in the latest currency, built only from the filer's own
  restated figures (usually the comparatives of later reports). Its `publication_date` and
  `accession` are those of the first filing with those figures (USD comparatives known in 2024
  never sit under a 2023 date). A period the filer never restated has none; a value the filer
  did not restate is absent from it.
- **Ratios and TTM** are computed inside one currency: TTM windows, sums, differences and
  prior-year averages read only that currency's rows. Around a change (a period published in the
  other currency within about two years), a summary reads only the values known on its own
  publication date: the comparatives its dating filing (or an earlier one) gave. The first year after a change thus averages with the filer's own
  comparative of the prior year; without one, the average-based ratios and the TTM that needs
  them are empty. A restated block is dated by its first filing with flows in that currency
  (balances only when it has no flow), like any summary.
- **Derived quarters** pair inputs of one unit, and a quarter in each currency is derived from
  inputs in that currency; a quarter first published in another currency than a half-year ending
  the same day never hides that half-year.
- **Guard**: a filing whose currency differs from the filings before and after it (EUR, USD, EUR) is
  taken for a convenience translation that won its own vote: its currency is not used to publish a
  period (`HOLD_BACK_ISOLATED` in `concepts/currency.py`, on; no such filing on the 673-issuer
  corpus), nor to date one: the period takes its values from the filings not held back (their latest
  vintage in its currency), and is dated by the first filing with money in the period's currency
  filed once it had ended. A value with no currency (a share count) dates a period only from such a
  filing (also for a single-currency issuer whose first report gives the period no dictionary
  money), so neither a held-back filing nor one whose currency did not settle dates values another
  filing first published up to a year later. When no other filing carries the period's flows, the
  held-back filing keeps the period (its currency, values and date). A quarter dated by a held-back
  10-Q can thus change currency and move to the next year's date once that 10-Q's comparative
  arrives. Known limit: a filing with the period's balances in its currency (a 6-K with the year-end
  balance sheet) can date flows first filed later. A period's balances are in its own currency: a
  half-year and a quarter ending the same day in two currencies each get their own.
- **Known limits.** Around a change, a row is the latest vintage of its tag: a comparative
  re-filed later with the same value is read as known only from the later filing, so a metric
  can stay empty (never wrong). A period whose only restated figures are balances gets no
  restated block (its comparative still serves the next year's average). In
  `fundamentals_rows`, rows of a period with no summary of its own follow the newest summary's
  currency, and on a date ending two summaries in two currencies both currencies' balances are
  output, each with the earliest of those summaries' publication.

The selection SQL keeps one row per concept, period **and unit** (the restatement flag compares
vintages of one unit only), so the `fundamentals_concepts` Recipe may return several rows for one
concept and period, one per currency: a reader taking Recipe rows directly must pick one, or go
through `summaries_from_rows` and `fundamentals_rows` (published series; `include_restated=True`
adds the restated rows, kinds `restated_concept` and `restated_metric`). Migration:
`docs/MIGRATION_CURRENCY_PER_PERIOD.md`.

## Curated concepts

The curated line items are data, in two levels (dictionary version 3.1.0):
`company_corpus/concepts/concepts.json` holds the meaning of each concept (label, statement,
instant, `kind` = `money`, `money/shares` or `shares`, `filed_before_period_end`, and the global
tolerances), and one table per
taxonomy, `concepts/tags/<table>.json`, holds that taxonomy's tags (its `taxonomy`, `namespace`, its
`position_version_prefix`, and per concept a `status`, `on_several`, preference-ordered `tags`,
`statement_only_tags`, `computed`, `rank` and `broad_tags`). The loaded tables are `us_gaap` and `ifrs_full`
(`DEFAULT_TABLES`). A full tag `ns:Tag` belongs to one table; the same bare name in two namespaces is
two tags; a table may borrow `dei:` cover-page tags. Each concept has one meaning, a
preference-ordered list of tags per taxonomy, and the statement it belongs on. In `tags/us_gaap.json`
48 concepts are `reviewed`; the other 23 keep their earlier chains and are marked `not_reviewed`. Beyond
the core lines the set includes `long_term_investments`, `preferred_stock`,
`noncontrolling_interest`, `equity_total`, `net_income_nci`, `acquisitions_net`,
`debt_proceeds`/`debt_repayments`, `restricted_cash`, `retained_earnings`, `treasury_stock`, `aoci`
and `pension_obligations`.

Figures of different meanings are different concepts: `payables` and `payables_and_accrued`,
`receivables` and `receivables_total`, `net_income` and `net_income_consolidated`, `cash` and
`cash_and_st_investments`, `long_term_debt`, `long_term_debt_lines`,
`long_term_debt_incl_current` and `debt_total`. `equity` is **parent-only**; the
NCI-inclusive figure lives in `equity_total`, so ROE and book value never divide parent income by
parent+NCI equity.

**IFRS combined capex line, flagged as a broad definition (TASK-63, dictionary 3.1.0; the
owner's choice of 2026-12-27).**
- `capex` (ifrs-full) takes
  `PurchaseOfPropertyPlantAndEquipmentIntangibleAssetsOtherThanGoodwillInvestmentPropertyAndOtherNoncurrentAssets`
  only as a fallback for the PP&E-only line. That line may include investment property and other
  non-current assets, so it is broader than the concept (and than the US
  `PaymentsToAcquireProductiveAssets`). It is listed in the entry's `broad_tags`.
- A broad tag is a fallback whatever the position or the filing: any narrow candidate of the
  period ranks before it (a PP&E-only line in a note beats the combined line on the face; a later
  filing re-reporting the year only as the combined line does not replace an earlier PP&E-only
  value). `conflict` compares a value only with candidates of its own scope, so a combined line
  that differs from the PP&E-only one is no conflict. A PP&E-only line filed as 0 therefore beats
  a non-zero combined line, unflagged.
- Every value it gives carries `broad_definition: true`: on the selection row, the Recipe, the
  view's concept rows, the summary value and the corpus rows (`normalized_rows`, kind
  `reported`).
  - A derived quarter is broad when either input is: a FY from the combined line less a 9M from
    the PP&E-only one mixes the two scopes.
  - A concept gap row is broad when any candidate is.
  - A metric (`metrics_from_broad`) or TTM value (`PeriodSummary.ttm_from_broad`) is marked when
    its value moves or disappears without the broad values, as for derived inputs: corpus rows of
    kinds `derived` and `derived_ttm` and the view's metric rows carry `broad_definition`, and
    the HTML summary shows `(broad definition)`. The mark can be conservative: a quarterly TTM
    whose broad parts cancel out (interims on the combined line, FY on the PP&E-only one) is
    marked although its value equals the narrow FY. Metric gap rows (no value) carry `false`.
  - A reader that wants PP&E-only capex and the metrics built on it drops every row flagged so.
- Dictionary rules: a broad tag is a later tag of its own chain, listed once; only a `first`
  entry takes one; a computed total cannot read a concept with broad tags in the same table (it
  is never flagged). Sums and computed totals are `false`; a row written before 3.1.0 (no key)
  reads `false`.
- `cfo` stays the reported total: the IFRS continuing-operations line
  (`CashFlowsFromUsedInOperatingActivitiesContinuingOperations`) is not mapped (IFRS 5: the
  cash-flow total includes discontinued operations; a separate concept later, TASK-201).
- Measured on the chantier 10 blind set (47 STOXX 600 issuers, main against this change): 22 empty
  truth values filled, 20 within 1% and 2 differing from the reader (Telefónica: a net face line
  under a company tag against the standard tag's gross payments); all 22 flagged. Across all 851
  summaries: 160 capex values added (12 issuers, every one flagged), none changed or removed, no
  summary re-dated, no `conflict` changed; 29 TTM FCF margins added, all marked; the
  point-in-time metrics resting on them are marked (free cash flow 160, total payout 143, cash
  conversion 125, FCF to debt 100, FCF margin and capex intensity 35 each).

Of the 48 concepts reviewed for US GAAP, 41 are reviewed in the `ifrs_full` table (as reviewed on
NatWest, AstraZeneca and JBS) and 7 are absent from it or `not_reviewed` there (`short_term_debt` is
`not_reviewed`); the table has 10 `not_reviewed` entries in total. Some concepts are deliberately empty or absent for IFRS
filers (the total debt family, `shares_outstanding`, `revenue` and `interest_net` off the statement):
see `tags/ifrs_full.json` for the exact list. Values are stored as filed, in the filing's reporting
currency (GBP, CAD, ...), so the unit is on each value, not on the concept: `concept_catalog()`
entries carry `kind`, not a unit.

Which taxonomy answers (`selection.py`): a position places a fact only through its own taxonomy's
`position_version_prefix` (an extension element never places a dictionary tag). For one concept and
period, one taxonomy answers: that of the latest filing with a candidate (on the same filing, the one
on the statement, then table order), so a filer that moved from IFRS to US GAAP gets one row. A sum
concept's candidates are its statement lines, and a computed total reads its own taxonomy. Note the
asymmetry: within one taxonomy an older statement value beats a newer note; across taxonomies the
newer filing's taxonomy answers. A restatement across taxonomies does not raise `conflict` (the
replaced value is tracked per tag), and a note value from another taxonomy can answer when the
answering taxonomy's tag is statement-only and off the statement.

Tag choices that still matter to a reader:

- `net_income` is the parent's share (`NetIncomeLoss`, after NCI); `ProfitLoss` is the consolidated
  total. A filer whose income statement only has
  `NetIncomeLossAvailableToCommonStockholdersBasic` gets that line, which is after preferred dividends.
  A filer showing both lines with different values is flagged `conflict`, which here only reflects the
  dividends. `net_income_nci` is the NCI part, for reconciliation only.
- `pretax_income` leaves out the domestic-only subtotal: for a multinational it would make the tax
  rate use domestic pretax income. Some filers tag only the domestic and foreign parts
  (`pretax_domestic`, `pretax_foreign`); their sum stands in for pretax income.
- `long_term_investments` are noncurrent marketable securities, which net debt must offset for
  cash-rich issuers. Financial issuers tag them differently, and net debt is flagged by sector.
- `long_term_debt` holds noncurrent totals only, so it does not overlap the current portion:
  `LongTermDebtNoncurrent`, then `LongTermDebtAndCapitalLeaseObligations` (which includes finance
  leases), then `LongTermNotesAndLoans`. Narrower lines (`LongTermLineOfCredit`,
  `SeniorLongTermNotes`, ...) can be one part of the debt: `long_term_debt_lines` adds up those on
  the balance sheet. Totals that include current maturities are in `long_term_debt_incl_current`
  (`LongTermDebt`, ...), and totals that also include short-term borrowings in `debt_total`.
- `sga_expense` ranks its chain first (`rank: chain_first`): `SellingGeneralAndAdministrativeExpense`
  wherever it is filed, else `GeneralAndAdministrativeExpense`. A filer showing G&A and selling
  lines on the face and the SG&A total only in a note gets the total (Applied Materials FY2025:
  1,768 m, not the G&A line's 910 m), flagged `conflict` since the G&A line differs. Its derived
  quarters pair a year and a year-to-date of one tag only (`quarters:mixed_tags` counts the others).
- `debt_components` sums the debt lines of a balance sheet with no noncurrent debt figure (REITs,
  banks with an unclassified balance sheet): `SeniorNotes`, `UnsecuredDebt`, `SecuredDebt`,
  `NotesPayable`, `NotesAndLoansPayable`, `ConvertibleNotesPayable`, `LoansPayable`,
  `ConvertibleDebt`, `LineOfCredit`, `OtherBorrowings` (the last two decided by Marc, 2026-12-22).
  When the sum holds a non-zero line of `SHORT_TERM_HOLDING_LINE_TAGS` (`LineOfCredit`,
  `OtherBorrowings`) and no current debt line is on the balance sheet, current debt found only in
  a note is not added: it is usually inside that line (Manhattan Bridge FY2025: line of credit
  17.6 m on the face, short-term borrowings 6.2 m in a note; Western Alliance FY2025: borrowings
  5,240 m on the face, short-term borrowings 3,848 m in a note). A note figure larger than the
  whole sum is still added (it cannot be inside it). The cost: a real separate short-term figure
  filed only in a note, smaller than the sum, is lost.
- `interest_expense` keeps the statement order. Ford FY2020: its face line is filed only with a
  dimension, so the plain `InterestExpenseDebt` fact (46 m, a note) answers, flagged `conflict`
  against `InterestExpense` (5,051 m); decided by Marc, 2026-12-22.
- `cash`: `Cash` counts only on the balance sheet. In a note it can be one part of a line that
  bundles cash and short-term investments.
- `preferred_stock` prefers the carrying value (`PreferredStockIncludingAdditionalPaidInCapital`) over
  the par-only `PreferredStockValue`, which is zero or par at most filers and absent at some banks.

## How a concept gets its value (SEC)

`company_corpus/concepts/selection.py` generates one SQL statement from the dictionary. The F1 engine
and the open-data-store Recipe `fundamentals_concepts` run the same statement, so they give the same
values. Facts are stored as filed, by tag; which tag answers a concept is decided when reading, so
changing the dictionary changes no stored row.

For one concept and period, the candidates are the latest known value of each of its tags. They rank
by position (on the concept's statement, on another primary statement, elsewhere), then latest
filing, then dictionary order. An entry with `rank: chain_first` (a `first` concept whose later tags
are parts of the first one's figure; today only `sga_expense`) puts the dictionary order before
all that; the default is `statement_first`. A `sum` concept (`long_term_debt_lines`, `debt_components`) adds the
balance-sheet lines of the latest filing that has a non-zero one: a later filing repeating only an
undrawn credit line (0) does not replace the earlier sum (Urban Edge FY2025). With no non-zero line
anywhere, the latest filing's zero sum stands (debt 0, not unknown), as before; a filer whose debt
sits under tags outside the dictionary then reads as debt-free. Zero lines are left out of the
sum's tags. Known limit: a later filing repeating only a non-zero part of the lines (a drawn
credit line) still replaces the sum. Each result carries:

| Field | Meaning |
|---|---|
| `location` | `statement`, `note`, `inferred`, `unknown`, `derived` |
| `on_statement` | the line is on the concept's statement, in the filing's own or borrowed positions |
| `conflict` | Another candidate differs by more than `conflict_tolerance` (1%), or the value replaced an earlier one of the same tag by more than `restatement_tolerance` (50%). Both are in the dictionary file. |
| `review_status` | `reviewed` or `not_reviewed` |
| `broad_definition` | The value comes from one of the entry's `broad_tags`: a line broader than the concept (dictionary 3.1.0; today only the IFRS combined capex line). False for sums and computed totals. |
| `dictionary_version` | The dictionary used |

### Facts filed before their period ended

A balance or a flow cannot be known before its period ends: a fact filed before (a wrong context, a
pro forma figure) is not a candidate. The rule is per concept in `concepts.json`:
`filed_before_period_end` is `drop` at the top level and `keep` only for `dividends_per_share` (a
dividend declared ahead of its quarter is a real fact). It applies to computed totals and sums too. A
fact is early when its filing day, read in New York (`DEFAULT_FILING_TZ`, a parameter of
`selection_sql`), is before its period end; a filing made on the period's last day is on time. F1 and
the store Recipe share the rule (one SQL statement), so a dropped fact leaves the concept empty for
that period unless an on-time candidate exists. One boundary differs: F1 reads the `filingDate`, the
store the acceptance instant, and EDGAR gives a filing accepted after 17:30 ET the next business
day's `filingDate`, so a filing accepted late just before a period end can be early in the store and
on time in F1. The restatement flag works per tag, before the concept rule: a dropped early vintage
can still set `conflict` on a later value of the same tag. A period whose rows were all early facts
of `drop` concepts has no row left, hence no summary; and an issuer whose only quarterly rows were
early has no filed quarter left, so it gets no quarterly summaries, while each of its half-years
gets a semi-annual one (decided per period since 0.4.0, see [Derived quarters follow-ups
(0.4.0)](#derived-quarters-follow-ups-040)). The
selection needs `known_at` as a TIMESTAMPTZ (`run_selection` refuses a naive timestamp), so the
DuckDB session `TimeZone` never moves the boundary.

Positions come from the SEC Financial Statement Data Sets (`company-corpus statements`). Those files
come out after the quarter ends, so the newest filings have no positions yet: such a filing borrows
those of the issuer's latest earlier filing, marked `inferred`. The value itself always comes from
the new filing. Each `xbrl --write` and `store-batches --write` (not with `--offline`) looks for a newly published file, so
the real positions replace the borrowed ones at the next run, without changing any stored fact.
Absent values stay empty: a line tagged only with a dimension or a share class is not in
`companyfacts`, and the run report counts it as `on_statement_no_value`.

Only financial reports count (`Config.store_report_forms`): 10-K, 10-Q, 20-F, 40-F, 6-K, 8-K and
their variants. A proxy statement tags net income in its pay table, sometimes at the wrong scale, and
would otherwise replace the 10-K's figure.

Known limits:

- Bulk files do not say which column a line is in, so a comparative period inherits its filing's
  location.
- F1 orders filings by filing date and the store by acceptance time: two filings of the same day can
  differ.
- `cash` of a bank is `CashAndDueFromBanks`, without interest-bearing deposits at other banks.
- A filing with two durations ending on one date can raise a spurious `conflict` in F1 (the store
  drops such a pair as `ambiguous_observation`).
- `liabilities` is computed when no total is filed: total liabilities and equity, minus total equity
  (else parent equity), minus the first mezzanine line, all from the balance sheet, marked `derived`.
  A filing newer than the bulk files gets no computed total until its real positions arrive.
  Parent `equity` and `net_income` are never computed, and metrics built on them stay empty.

## Derived metrics (single period)

Computed by `compute_derived`. Each metric is emitted only when **all** its
required inputs are present; additive *components* (current debt, short-term
investments, leases) default to 0. Monetary metrics carry the reporting currency;
ratios are `%` or `x`.

| Metric | Definition |
|---|---|
| `total_debt` | SEC: the largest of three builds, since a partial chain can only come out low. Noncurrent + current; a total with current maturities + the short-term debt beyond them; `debt_total`. Noncurrent is the larger of `long_term_debt` and `long_term_debt_lines`. Current counts only the current debt lines on the balance sheet when there are some, two lines of one value counting once; it is `debt_current_total`, or `lt_debt_current` + `short_term_debt` when it is absent, or the larger of the two when it is smaller than one of them. The total with current maturities is `long_term_debt_incl_current`, or with no noncurrent figure the larger of it and `debt_components`. When it is within 2% (`SAME_DEBT_TOLERANCE`) of noncurrent + current it is that same debt, and the short-term debt is not added again. The cost: a gross total within 2% of a build net of issuance costs hides a real short-term line of that size. EU and registers: `long_term_debt` + `lt_debt_current` + `short_term_debt`, with roll-up tags not double-counted |
| `total_debt_incl_leases` | total debt + operating lease liabilities + the finance lease liabilities total debt does not already hold. SEC: the tags in `LEASE_INCLUSIVE_NONCURRENT_TAGS` (`LongTermDebtAndCapitalLeaseObligations`) and `LEASE_INCLUSIVE_CURRENT_TAGS` (`…Current`) hold their own part, those in `LEASE_INCLUSIVE_TOTAL_TAGS` (`…IncludingCurrentMaturities`, `DebtAndCapitalLeaseObligations`) both parts, read from the build that gave total debt; builds within `SAME_DEBT_TOLERANCE` of it are the same debt, so a part held by any of them is held (under-counting leases is the safe side). `DebtCurrent` is not read as holding leases. Target FY2025: 20,290 m, not 22,403 m. EU and registers: every lease line is added |
| `net_debt` | total debt − cash − short-term investments − **long-term investments** |
| `net_cash` | −`net_debt` (positive = net cash; offsets ST **and** LT investments) |
| `ebitda` | operating income + D&A |
| `free_cash_flow` | CFO − capex |
| `working_capital` | current assets − current liabilities |
| `tangible_book_value` | common equity (− preferred) − goodwill − intangibles |
| `nopat`, `invested_capital` | op. income × (1 − tax rate) ; total debt + total equity |
| `roic` | NOPAT ÷ invested capital (%) — **annual only** |
| `gross/operating/net/ebitda/fcf_margin` | the respective profit ÷ revenue (%) |
| `capex/rnd_intensity`, `sga_ratio` | the respective expense ÷ revenue (%) |
| `dividend_payout` | dividends paid ÷ net income (%) |
| `total_payout` | (dividends + buybacks) ÷ FCF (%) |
| `cash_conversion` | FCF ÷ net income (%) |
| `roe` | net income **to common** (− preferred div, unless `net_income` is already the line after them) ÷ equity (%) — **annual only** |
| `roa` | net income ÷ assets (%) — **annual only** |
| `effective_tax_rate` | income tax ÷ pretax income (%) |
| `debt_to_equity`, `debt_to_assets` | total debt ÷ equity / assets (x) |
| `net_debt_to_ebitda` | net debt ÷ EBITDA (x) — **annual only** |
| `interest_coverage` | operating income ÷ interest expense (x) |
| `cfo_to_debt`, `fcf_to_debt` | CFO / FCF ÷ total debt (x) — **annual only** |
| `current/quick/cash_ratio` | liquidity ratios (x) |
| `asset_turnover` | revenue ÷ assets (x) — **annual only** |
| `dso/dio/dpo` | receivables / inventory / payables ÷ (revenue or COGS ÷ 365) — **annual only** |
| `ccc` | DSO + DIO − DPO (days) — **annual only** |
| `book_value_per_share`, `tangible_book_value_per_share` | (common equity / TBV) ÷ shares |

**Net debt / net cash.** `net_debt` subtracts **long-term marketable securities**
(`MarketableSecuritiesNoncurrent`, ...) as well as cash and short-term investments —
without this it overstated net debt for cash-rich issuers (Apple read +$44B net
debt when it holds ~$78B of long-term securities and is ~$34B **net cash**). `net_cash`
is the positive mirror for readability. **ROIC** uses invested capital = total debt +
total equity (incl. NCI), with **no cash netting** — keeping the ratio sane for
cash-rich firms (validated against published values: Costco ~22%, Microsoft ~27%,
Walmart ~15%). **ROE** and book value are on a **common-equity** basis (net of
preferred), matching the per-share book values banks report (verified vs BofA / JPMorgan).

### Overlap-aware aggregation (no double counting)

The first two overlaps apply only to the EU and register path (`debt_rule="tags"`), whose chains
mix roll-ups and components, so the resolved source tag decides. On the SEC path each concept has one
meaning: `LongTermDebt` is in `long_term_debt_incl_current` and `DebtCurrent` in `debt_current_total`, and
`total_debt` is built from the concepts (see the table above). Three FASB-confirmed overlaps:

- **`LongTermDebt`** is the roll-up (`= LongTermDebtCurrent + LongTermDebtNoncurrent`).
  When it is the resolved tag, the current portion is *not* added again (EU and registers).
- **`DebtCurrent`** already includes current maturities of long-term debt; when it
  backs `short_term_debt`, the separate current portion is *not* added again (EU and registers).
- **`CashCashEquivalentsAndShortTermInvestments`** already includes short-term
  investments; when it backs `cash` (on the SEC path, when `cash_and_st_investments` stands in for
  `cash`), STI is *not* subtracted/added again in `net_debt` / `cash_ratio`.

### Guards

A ratio with a non-meaningful denominator is omitted rather than emitting a
misleading number: `roe` / `debt_to_equity` when equity ≤ 0, `effective_tax_rate`
when pretax income ≤ 0. (Several large issuers carry negative book equity from
buybacks.) `roe`/`roa` are stock/flow ratios and are therefore **annual only** in
the single-period block — their sub-annual signal is carried by the TTM versions.

## Financial-sector flagging

Banks and insurers (SIC 6000–6499) have no classified balance sheet, no COGS, and
treat interest and cash as operating items, so metrics like EBITDA, net debt,
coverage and liquidity ratios are low-information for them. **Nothing is dropped** —
every derived metric carries a boolean `sector_relevant` (False for the
sector-sensitive set when the issuer is financial). This keeps the corpus complete
and consistent (a metric's presence never depends on whether the SIC was fetched);
a consumer that wants to exclude bank EBITDA can filter `sector_relevant == False`.
`sic` and `is_financial` are surfaced on every output row.

**The SIC is point in time (TASK-178).** Each F1 period takes the filer's SIC in the quarterly
Financial Statement Data Set that holds the filing dating the period (`sub.txt`, kept on every row
of the issuer's statements file): a snapshot at most about a quarter after the filing, not the
code at the filing instant. Else it takes the code of the issuer's latest bulk filing filed on or
before the period's publication date (same-day filings by acceptance time); a later code is never
used. A restated block (TASK-62) takes the code as of its own first filing, and its rows carry it.
With neither (a filing older than the bulk files, no statements file), `Config.f1_sic_fallback`
decides: `current` (default, the earlier behaviour: today's code from the submissions JSON, a
look-ahead) or `unknown` (`sic` and the sector flags null). A code is four ASCII digits
(`normalize_sic`); with no valid code from the submissions JSON either, the sector is unknown. The `xbrl` coverage counts
`sic:filing`, `sic:earlier`, `sic:current_fallback` and `sic:unknown`. Measured on the SEC
datasets of 2010, 2014, 2018, 2022 and 2026 Q1: 457 of 5,054 annual filers present in two or
more of them changed SIC (9%), and 55 moved in or out of 6000–6499 (Jefferies 2400 → 2011 →
6211, Bread Financial 7389 → 6141). Summaries built by the store readers
(`summaries_from_rows`) still take one `sic` from their caller: they are not point in time.

Statements files written before this change have no `sic`. Rebuild them with
`statements --write` over the same `--ciks` / `--universe` as the F1 run (it rebuilds the issuers
passed from the archived quarters; it also asks for any quarter since 2009q1 not on disk, and with
`statements_keep_archives` off it downloads every quarter again), then regenerate F1. Without that
step, and with `statements_keep_archives` on and the archive set up, the pipeline's
`refresh_statements` adds `sic` to an issuer's file at the next new quarter, and its F1 sector
flags change then; with it off, F1 stays on `sic:current_fallback` until the rebuild. The rebuilt files also change the statements hash that
`store-batches` records in its inputs.

## Derived quarters

Since 0.3.0. Many issuers file their cash-flow statements **year to date**: 3, 6 and 9 months in
the 10-Qs, then the fiscal year in the 10-K (Alphabet, Meta and Oracle among them). Only Q1 is then
a filed quarter. `concepts.quarters.with_derived_quarters` adds the standalone quarters to a
selection, as ordinary `quarterly` rows marked derived; the store is never touched (a producer
publishes what was filed, anything computed is a reader's recipe).

| Quarter | Formula (`derived`) | Inputs |
|---|---|---|
| Q2 | `6M - Q1` | 6-month YTD (`semiannual`) minus Q1 (`quarterly`) |
| Q3 | `9M - 6M` | 9-month YTD (`ytd9`) minus 6-month YTD |
| Q4 | `FY - 9M` | fiscal year (`annual`) minus 9-month YTD |

Rules:

- **Filed wins.** A quarter filed for the concept, entity, basis, source and period end is never
  derived or replaced.
- **Both inputs or nothing**, same concept, entity, basis, source, unit and fiscal-year start;
  never chained from another derived quarter. The derived span must fall in the quarterly band
  (81 to 101 days), else nothing (`quarters:not_a_quarter`).
- **Year-to-date chains only.** A 6-month row that starts strictly inside a 9-month span or a
  fiscal year of the issuer (a second half, H2) is no 6-month YTD: it never pairs with the Q3
  sharing its start (`quarters:not_year_to_date`), and the Q4 then comes from `FY - 9M` when both
  are filed. An annual span overlapping another annual span of the issuer (a trailing-twelve-month
  disclosure, as Amazon files) does not count as a fiscal year for this test.
- **Odd results stay visible**: a negative difference is kept, marked derived.
- **Eligible concepts**: money flows only (`kind == "money"` and not instant): `revenue`,
  `cost_of_revenue`, `gross_profit`, `operating_income`, `pretax_income`, `pretax_domestic`,
  `pretax_foreign`, `income_tax`, `net_income`, `net_income_consolidated`, `net_income_nci`,
  `interest_expense`,
  `interest_net`, `rnd_expense`, `sga_expense`, `dep_amort`, `stock_comp`, `cfo`, `cfi`, `cff`,
  `capex`, `acquisitions_net`, `asset_sale_proceeds`, `buybacks`, `dividends_paid`,
  `preferred_dividends`, `debt_proceeds`, `debt_repayments`, `finance_lease_principal`.
  Per-share and share-count concepts (6M EPS minus Q1 EPS is not the quarter's EPS) and balances
  are never derived.
- **Q4 for every issuer.** Almost nobody files a standalone Q4 (Microsoft and Amazon file 9M and
  FY too), so `FY - 9M` is derived for every issuer and every eligible concept: each fiscal
  year-end gets a quarterly summary.

**Marker.** A derived row copies its later input and sets `frequency = "quarterly"`,
`period_start` (the day after the earlier input ends), `value`, `location = "derived"`,
`original_tag = "derived:<later input's tag>"` and `derived` (the formula); `conflict` and
`broad_definition` are either input's, `on_statement` both inputs'. Filed rows carry no `derived` key. In a `PeriodSummary`,
every value has `derived` (the formula, or null for a filed value) and its `tag` is the later
input's filed tag; `metrics_from_derived(summary)` names the point-in-time metrics that rest on a
derived value (free cash flow, FCF margin, capex intensity...). Those metrics' rows carry
`derived = "derived input"` in `normalized_rows` (null otherwise). Since 0.4.0 a TTM metric resting
on a derived Q2/Q3 is marked too (`PeriodSummary.ttm_from_derived`, see [Derived quarters
follow-ups (0.4.0)](#derived-quarters-follow-ups-040)). The documents never present a derived value
as reported: `render_summary_html` and the plain-text summary show the formula next to the value
(`14276000000 USD (derived: FY - 9M)`), mark a metric resting on one `(from derived values)`, TTM
metrics included since 0.4.0, and then say that derived values are computed from filed
year-to-date values.

**Restatements.** A derived value subtracts the latest selected vintage of each input, like any
selection value, so a restated FY minus a 9M that was never restated is possible: the difference
then mixes two vintages. Example: Target's quarterly summary at 2014-02-01 gains a derived
`gross_profit` of 5,600 (USD millions; FY 21,240 from the 2016 10-K minus 9M 15,640 from the 2014
10-Q), and since `compute_derived` prefers a gross profit line to revenue minus cost of revenue,
its `gross_margin` moves from 27.61 % (filed revenue 20,893 minus cost of revenue 15,124) to
26.80 %.

**Point in time.** A derived quarter exists only once both inputs are public. The row compares
the two inputs' selected vintages: its `known_at`, `filing_ref` and `source_doc_id` are those of
the vintage known last. The selection keeps the latest vintage of each value, so that is usually a
re-filing (next year's comparative, possibly a 10-Q for a Q4) rather than the first publication,
as for a filed row. A summary's publication date and accession take a derived value at the later of
its two inputs' **first** filings (the `fundamentals` vintages on the store path, the
companyfacts points on F1), so a derived Q4 is dated by the 10-K, and a period whose duration
values are all derived is dated by them alone (an earlier filing that only holds the period's
balances does not date it, nor, since 0.3.1, does it date any period with a flow filed once it
ended: see Period model). With an `as_of`, run the selection on the vintages and positions
known at that instant and derive from that selection: the day before a 10-Q is accepted its
quarter does not exist, the day after it does (`tests/live/test_derived_quarters_real.py`, on
Alphabet's Q3 2024). A summary's publication date is the period's **first** publication, not a
bound on its values: without `as_of`, the values are the latest vintages (restatements and
derived values included) under that first date, for derived and filed values alike. Only `as_of`
on the selection is point in time. An input whose tag is not among the first filings at hand (a
summed or `computed:` total, or a selected row without vintages) is dated by its selected vintage
instead: later than its first publication, never earlier.

**6-month rows.** A 6-month (`semiannual`) row redundant with a quarter is a derivation input,
like `ytd9`: `hidden_semiannual(rows)` returns those period ends, the summaries and the
fundamentals view leave them out, and the filed rows stay available as filed (`companies_facts`,
the store). Since 0.4.0 the rule is the one of [Derived quarters follow-ups
(0.4.0)](#derived-quarters-follow-ups-040) (R1), decided per period end: a quarterly filer's H1
and H2 are hidden, a semi-annual reporter keeps its 6-month rows even when it also files a 9M, and a
year missing its Q1 keeps its 6M. Which summaries an issuer gets is decided per period too (R2);
quarterly summaries still need at least one **filed** quarter, so a derived quarter (say from a
single 9-month YTD) never gives a semi-annual reporter quarterly summaries.

**Paths.** `build_summaries` / `attach_ttm` (F1) and the store readers' `summaries_from_rows`
share one computation (`concepts.summaries.with_quarters`). Validated on the recorded real
issuers (Alphabet, Meta, Oracle from FY2022: every derived quarter equals the hand subtraction of
the filed values; Microsoft and Amazon: filed values unchanged and, from FY2022 on, the additions
are derived Q4s; Amazon earlier also gains a few derived Q2/Q3, from cash-flow lines it filed year
to date in 2012 and 2015).

Checked against the filing text on 2026-11-27: each year-to-date capex input of three pinned
years was found in the cash-flow statement of the filing that first reported it (primary document
converted with `company_corpus.live.documents`; USD millions).

| Issuer | Period (input) | Filed | Document | Found | Line |
|---|---|---|---|---|---|
| Alphabet | 2024-03-31 (3M) | 12,012 | 10-Q 0001652044-24-000053 | yes | Purchases of property and equipment (12,012) |
| Alphabet | 2024-06-30 (6M) | 25,198 | 10-Q 0001652044-24-000079 | yes | Purchases of property and equipment (25,198) |
| Alphabet | 2024-09-30 (9M) | 38,259 | 10-Q 0001652044-24-000118 | yes | Purchases of property and equipment (38,259) |
| Alphabet | 2024-12-31 (FY) | 52,535 | 10-K 0001652044-25-000014 | yes | Purchases of property and equipment (52,535) |
| Meta | 2024-03-31 (3M) | 6,400 | 10-Q 0001326801-24-000049 | yes | Purchases of property and equipment, net (6,400) |
| Meta | 2024-06-30 (6M) | 14,573 | 10-Q 0001326801-24-000069 | yes | Purchases of property and equipment, net (14,573) |
| Meta | 2024-09-30 (9M) | 22,831 | 10-Q 0001326801-24-000081 | yes | Purchases of property and equipment, net (22,831) |
| Meta | 2024-12-31 (FY) | 37,256 | 10-K 0001326801-25-000017 | yes | Purchases of property and equipment (37,256) |
| Oracle | 2024-08-31 (3M) | 2,303 | 10-Q 0000950170-24-104905 | yes | Capital expenditures (2,303) |
| Oracle | 2024-11-30 (6M) | 6,273 | 10-Q 0000950170-24-134973 | yes | Capital expenditures (6,273) |
| Oracle | 2025-02-28 (9M) | 12,135 | 10-Q 0000950170-25-037143 | yes | Capital expenditures (12,135) |
| Oracle | 2025-05-31 (FY) | 21,215 | 10-K 0000950170-25-087926 | yes | Capital expenditures (21,215) |

Hence the derived capex quarters: Alphabet 2024 Q2 13,186, Q3 13,061, Q4 14,276; Meta 2024 Q2
8,173, Q3 8,258, Q4 14,425; Oracle FY2025 Q2 3,970, Q3 5,862, Q4 9,080 (pinned in
`tests/live/test_derived_quarters_real.py`).

**Migration (0.3.0).** Outputs gain derived rows; filed rows unchanged. F1 and store summaries
gain derived values (marked `derived`), a quarterly summary at each fiscal year-end, the metrics
computed on them, and quarterly TTM at Q2/Q3 of year-to-date filers. Corpus rows gain a
`derived` key on reported rows (the formula) and derived-metric rows (`"derived input"`); read
it with `.get` (older rows lack it). A consumer that treated every `quarterly` value as filed
must read `derived`; one that rebuilt Q4 as FY - 9M itself can read the derived row instead.

**Migration (0.3.1).** A period is no longer dated by its balance sheet when its flows were filed
later (see Period model). Summaries of such periods get a later `publication_date` and a new
accession: mostly the first XBRL years of an issuer, where a 10-Q's comparative balance sheet
dated the prior years, and new foreign filers (a 6-K before the first 20-F). No value or metric
changes. F1 records of those periods get a new `doc_id` and `filing_date`; `xbrl --write` prunes
the old ones, but refuses an issuer whose stale records exceed `f1_prune_max_fraction` (a short
history, such as a new foreign filer): rerun it with `--allow-shrink`. Copies already in the
vault or a RAG index are not removed. A fiscal-year-end quarter with a filed quarterly flow but
no derived Q4 is dated by that flow's filing. The store reader without vintages is unchanged.

## Derived quarters follow-ups (0.4.0)

Since 0.4.0. Four follow-ups of the derived quarters, and the fundamentals view moved into
company-corpus so that a reader (the MCP) no longer rewrites these rules. The guiding principle
(R0): **hide only what is redundant; what fills a gap stays visible.** Hiding never deletes: a
hidden 6-month row stays in the selection and the store, as filed. Overlap between frequencies is
normal (the fiscal year already covers its quarters); a series incoherent within one frequency
(a semi-annual series of H2s only) is not.

**R1 — one hiding rule, per period.** `concepts.quarters.hidden_semiannual(rows) -> set[date]`
(one issuer, rows with their derived quarters) returns the 6-month period ends redundant with a
quarter. A 6-month end is hidden when a `quarterly` row of the entity (any concept, basis or
source) ends on that date and that quarter is:

- **filed**, or
- **derived in a fiscal year that has a filed quarter**: the fiscal year is the span
  (`period_start` … `valid_date`) of the derived quarter's later input (the 6M, 9M or FY it was
  computed from), and it has a filed quarter when a filed `quarterly` row of the entity lies inside
  it.

A fiscal year's **lone second half** (a 6-month row starting strictly inside a fiscal-year span of
the entity) is also hidden when that fiscal year has a filed quarter: with the FY and the filed
quarters it is redundant, and kept alone it would make an H2-only semi-annual series. A derived row
whose formula or later input is unknown (`DERIVED_UNKNOWN`) never hides. Effects:

- a quarterly filer's H1 is hidden (filed Q2, or a derived Q2 whose 6M holds the filed Q1), and so
  is an H2 it tags at its fiscal year-end (= Q3 + Q4);
- a semi-annual reporter that also files a 9M keeps its H1/H2: its derived Q3/Q4 sit in fiscal
  years without a filed quarter;
- a quarterly filer missing one Q1 keeps that year's 6M (no derived Q2: it fills a gap).

Before 0.4.0 company-corpus hid a 6M wherever any quarterly row ended, and the MCP had its own,
narrower rule (filed quarters and derived Q2s only). Both are replaced by R1.

**R2 — summaries per period.** `group_periods` (shared by `build_summaries` and
`summaries_from_rows`) no longer decides the semi-annual summaries issuer-wide:

- **semiannual**: a summary for every 6-month period end R1 does not hide, whatever the issuer
  does in other years. An issuer that was semi-annual until 2018 and quarterly from 2019 gets H1/H2
  summaries, with their metrics, for its semi-annual years;
- **quarterly**: unchanged, every quarterly period when the issuer has at least one **filed**
  quarter (a semi-annual reporter's derived Q3/Q4 get no quarterly summary);
- **annual**: unchanged.

An older semi-annual year that also filed a 9M, of an issuer that later files quarters, has both its
H1/H2 and its derived Q3/Q4 summaries: H2 overlaps Q3 + Q4, each series stays coherent. R2 only
adds summaries, never removes or re-dates one (D4, below, is the exception).

**R3 — TTM marked when it rests on derived quarters.** A TTM metric is marked when its value moves
or disappears once the derived Q2/Q3 are removed from the TTM flow series (the definition of
`metrics_from_derived`, applied to the TTM block). The marks are computed at TTM attach time and
kept on the summary: `PeriodSummary.ttm_from_derived` (a frozenset of TTM keys, empty by default).
A derived Q4 never enters TTM, so it never marks one. Readers: `rows_from_base` (`derived_ttm` rows
carry `derived` = `"derived input"` when marked, else null), the F1 HTML (` (from derived values)`
after a marked TTM value) and the view below. The EU and register paths compute no marks.

**R4, R5 — the fundamentals view.** `company_corpus.concepts.view.fundamentals_rows(rows,
summaries, *, dictionary=None) -> list[dict]` turns one issuer's selection rows (as `run_selection`
returns them, with or without their derived quarters) and that issuer's summaries
(`summaries_from_rows` or `build_summaries` of 0.4.0, so the TTM marks exist) into the rows a
fundamentals reader outputs:

- **concept rows** (`kind` = `KIND_CONCEPT`, `"concept"`), in `with_quarters` order: the selection
  row's fields plus `derived` (the formula, null on a filed row), `period_published` and
  `period_accession` (R4): the publication date and accession of the summary with the row's own
  `(valid_date, frequency)`, **filed rows included**. An instant (balance) row takes the summary
  ending on its date with the earliest publication, the annual one on a tie. A row whose period
  has no summary gets null for both. `known_at` and `filing_ref` stay those of the selected
  (latest) vintage;
- **metric rows** (`kind` = `KIND_METRIC`, `"metric"`), summaries in the given order, each one's
  point-in-time block then its TTM block: `entity_scheme`, `entity_value`, `period_end`,
  `frequency` (store label, `semiannual`), `key`, `label`, `value`, `unit`, `ttm`,
  `sector_relevant`, `derived` (`DERIVED_INPUT`, `"derived input"`, when the metric rests on a
  derived quarter: `metrics_from_derived` point in time, `ttm_from_derived` for TTM; else null).

Applied inside: the derived quarters (idempotent), R1 hiding on concept and metric rows alike,
`ytd9` rows never output, every instant row output whatever its date, metrics with a null value
left out. Left to the caller: identity columns (cik, name), origin, the concept, metric, frequency
and date filters (including "a duration frequency brings the instants dated at its period ends"),
sorting, paging and size caps. Deterministic for a given input order; the input is not modified.
`fundamentals_rows`, `DERIVED_INPUT`, `KIND_CONCEPT` and `KIND_METRIC` are public
([`PUBLIC_API.md`](PUBLIC_API.md)); the pieces behind them stay internal.

**Migration (0.4.0).**

- **F1 regeneration adds semi-annual records (R2), prunes and re-dates none, except D4 (below).**
  Scan of the local corpus before D4 (672 issuers): 12 semi-annual summaries added on 8 issuers,
  0 removed, 0 re-dated, 0 changed on stable fields: Ally 2009-06-30 and 2009-12-31, Baidu
  2019-06-30 and 2020-06-30, GM 2009-07-09 and 2009-12-31, Brixmor 2011-06-27 and 2011-12-31,
  American Homes 4 Rent 2011-12-31, Fortinet 2009-06-17, ServiceNow 2010-12-31, Royalty Pharma
  2020-06-17. The full scan with D4 adds the same 12.
- **Several additions are stub or successor periods, not half-years**, spans that fall in the
  161–201-day band: GM 2009-07-09 (predecessor) and 2009-12-31 (successor, from 2009-07-10),
  Brixmor 2011-06-27 (predecessor, from 2011-01-01) and 2011-12-31 (successor, from 2011-06-28),
  American Homes 4 Rent 2011-12-31 (inception, from 2011-06-23), Royalty Pharma 2020-06-17,
  Fortinet 2009-06-17. They are
  accepted: they are the only filed values for those spans, and the MCP already shows them as
  semi-annual concept rows.
- **`period_published` is the period's first XBRL publication.** GM's 2009 periods are dated
  2012-02-27 (its first XBRL 10-K), not 2010-04-07 (the pre-XBRL 10-K that first reported them):
  later than the first publication, never earlier.
- **A filed row's `period_published` can precede that row's own first filing**, when a derived
  value first published the period. Caterpillar Q4 2024 is dated by its 10-K (2025-02-14, through
  the derived Q4), while its filed 3-month facts came only in a 2026 8-K recast. It is the period's
  publication, not the row's.
- **F1 HTML** of summaries with a marked TTM changes, so their hashes change. Corpus `derived_ttm`
  rows gain a `derived` key (read it with `.get`; older rows lack it).
- **Competing derivations (D4) change four issuers (0.4.0 figures; the 0.5.0 tolerance and gap rows
  supersede them, see "Migration (0.5.0)" below).** Full-corpus scan of the D4 code (672
  issuers, two runs byte-identical, 0 errors) against the scans before D4: Deckers, Kyndryl,
  Regions Financial and Viatris lose their 26 ambiguous derived quarters, listed below, and the
  quarterly metrics resting on them. No summary is removed, no hidden 6-month end changes, and no
  other issuer changes. Regions was stable across runs before D4 (its row order always met the
  same candidate), so only the full scan found it. Two consequences change a value or a date
  rather than removing it:
  - Four Deckers `net_debt_to_ebitda_ttm` values, which varied by run before D4, are now always
    the second of each pair: 2013-12-31 −0.912014 / −0.912266, 2014-03-31 −0.961843 / −0.962111,
    2014-06-30 −0.639443 / −0.639625, 2014-09-30 0.153950 / 0.153991. TTM saw the dropped
    `9M - 6M` quarter as an ordinary quarter. Without it, TTM's own fiscal-year-end rule
    (`q4_rule="ytd9"`, Q4 = FY − 9M) supplies that quarter, as it did before chantier 12.
  - The Viatris Q4 2020 quarterly summary is re-dated from 2021-03-01 to 2021-11-08. It loses
    `revenue`, `pretax_income`, `income_tax`, `interest_expense`, `cfo`, `cfi`, `cff` and
    `debt_proceeds`. It also loses 9 derived metrics: `capex_intensity`, `ebitda_margin`,
    `fcf_margin`, `free_cash_flow`, `gross_margin`, `interest_coverage`, `operating_margin`,
    `rnd_intensity` and `sga_ratio`. It keeps `gross_profit` and `operating_income`. Viatris
    `fcf_margin_ttm` at 2021-06-30 disappears (it was 15.04).
- The real corpus is regenerated only on Marc's go.
- **MCP adoption** happens in the MCP's own chantier: `companies_fundamentals` replaces its
  assembly with `fundamentals_rows`. One difference to know: on duplicate `(period_end, frequency)`
  summaries the view keeps the first, the MCP's assembly kept the last.

**Competing derivations give no quarter (spec 13 D4, 0.4.0; explained gaps, 0.5.0).** Until 0.4.0,
when several derivations competed for one quarter, `with_derived_quarters` kept whichever the input
row order met first, so a value could change from one run to the next. It now collects every
candidate of a quarter (all formulas, all input pairs) before emitting. Candidates that agree give
one row: the first by formula order (`6M - Q1`, `9M - 6M`, `FY - 9M`), then the earlier input's end
and start, then the later input's filing and document. Candidates that disagree give no derived
quarter, counted once per quarter in `quarters:ambiguous`. The derived quarters, hidden 6-month ends
and summaries no longer depend on row order.

*Rounding tolerance (0.5.0).* Candidates agree when
`max(values) - min(values) <= ROUNDING_UNITS * unit`, where `unit` is the rounding unit of the
reported scale, inferred from the inputs: the largest power of ten, capped at `ROUNDING_CAP`, that
divides every input value of every candidate of the key (a non-integral input gives 1). Both are
documented parameters of `company_corpus.concepts.quarters`, not public API (`PUBLIC_API.md`):
`ROUNDING_UNITS = 1` (one rounding unit) and `ROUNDING_CAP = 10**6` (SEC filers report at most in
millions; a run of round values such as 5,000,000,000 must not widen the tolerance to billions).
Quarters recovered this way are counted in `quarters:agreed_within_rounding`.

*Explained gaps (0.5.0).* An ambiguous quarter is no longer silently absent.
`ambiguous_quarters(rows, dictionary=None)` returns one record per ambiguous key with its
`candidates` (each: `value`, `formula`, `period_start`, and its two `inputs` with their filings),
and `fundamentals_rows` inserts it as a concept **gap row**: `value` None, `period_start` None,
`derived = "ambiguous"` (`AMBIGUOUS`), `location = "derived"`, plus `candidates`. It has every key a
selection row has: `review_status` and `dictionary_version` come, like `known_at`, `filing_ref` and
`source_doc_id`, from the candidate that makes the gap visible. Filed and derived concept rows carry
no `candidates` key (read it with `.get`). A metric that would have a value with some candidate of
an ambiguous quarter is a **metric gap row**: `value` None, `derived = "ambiguous input"`
(`AMBIGUOUS_INPUT`), and `ambiguous_inputs`, the list of `{concept, period_end}` it needs (a
pointer, not candidates). `metrics_from_ambiguous` computes the point-in-time marks. With several
ambiguous inputs every combination of candidates is tried, up to `MAX_COMBINATIONS` (64, a
documented parameter of `company_corpus.financials`, read at call time, not public API). Past it,
point-in-time metrics are detected under probes: for each candidate index i, every ambiguous concept
at its i-th candidate (clamped to its last), then every concept at a placeholder value of 1.0 (as
for TTM). A metric present under any probe points only to the concepts whose removal loses it under
the first such probe (all of them when none can be isolated). The search runs over that subset
alone (the other concepts held at that probe), and when the subset is itself past the bound the
metric is marked without trying. A metric present under no probe stays unmarked; none is missed
because its first candidate (e.g. 0) or the placeholder's magnitude against real inputs (e.g. a
negative FCF for `total_payout`) gives no value. The
F1 HTML and the corpus `derived_ttm` rows do not show gap rows: the ambiguous metric stays absent
there.

*`as_of`.* No special code: the rows passed in are the selection known at `as_of`, so an ambiguity
appears from the date its second, disagreeing input is selected. Before that the quarter is an
ordinary derived row, so under `as_of` a derived quarter can exist at one date and become a gap at a
later one. The gap row's `known_at`, `filing_ref` and `source_doc_id` are those of the first moment
two candidates outside the tolerance are both known.

On the local corpus (full scan, 672 issuers) 23 quarters remain ambiguous, all with exactly 2
candidates, on two issuers:

- Deckers (0000910521), fiscal-year change: 1 quarter, Q 2013-12-31 `dep_amort`, `9M - 6M`
  14,030,000 against `FY - 9M` 13,961,000. Its quarterly `dep_amort` and `ebitda` at 2013-12-31
  become gaps.
- Viatris (0001792044), 2020 merger year with two sets of 6M/9M spans (Mylan predecessor to
  06-28/09-27, Viatris to 06-30/09-30): 22 quarters. `cfo`, `cfi` and `cff` at 2020-06-28,
  06-30, 09-27, 09-30 and 12-31; `debt_proceeds` at 09-27, 09-30 and 12-31; `revenue`,
  `pretax_income`, `income_tax` and `interest_expense` at 12-31. For example, Q4 2020 `revenue` is
  11,946,000,000 against 3,623,500,000. The Viatris Q4 2020 summary keeps its other values and is
  re-dated from 2021-03-01 to 2021-11-08: its remaining derived values rest on the predecessor
  9M to 2020-09-27, first filed on that date.
- The view shows 33 metric gap rows over 18 keys: `capex_intensity` 1, `cash_conversion` 2,
  `ebitda` 1, `ebitda_margin` 1, `ebitda_margin_ttm` 2, `fcf_margin` 3, `fcf_margin_ttm` 2,
  `free_cash_flow` 3, `gross_margin` 1, `gross_margin_ttm` 2, `interest_coverage` 1,
  `interest_coverage_ttm` 2, `net_debt_to_ebitda_ttm` 4, `operating_margin` 1,
  `operating_margin_ttm` 2, `rnd_intensity` 1, `sga_ratio` 1, `total_payout` 3.
- Recovered by the rounding tolerance (agree within one rounding unit, so they have a derived value
  again, the first by formula order): Kyndryl (0001867072) Q 2021-12-31 `cff`, 1,040,000,000
  against 1,039,000,000, and `asset_sale_proceeds`, 5,000,000 against 6,000,000; Regions Financial
  (0001281761) Q 2015-12-31 `buybacks`, 78,000,000 against 79,000,000.

**Migration (0.5.0).** Full-corpus scan against 0.4.0 (`d687d68`; 672 issuers, two runs
byte-identical, 0 errors). Only four issuers change, plus one added summary:

- **TTM values removed (now gaps).** Deckers `net_debt_to_ebitda_ttm` at 2013-12-31, 2014-03-31,
  2014-06-30 and 2014-09-30 (0.4.0 gave the second candidate of each pair, e.g. 0.153991 at
  2014-09-30) are absent from the summaries and F1 and appear as metric gap rows in the view.
  Viatris at 2021-06-30 loses `ebitda_margin_ttm`, `gross_margin_ttm`, `interest_coverage_ttm` and
  `operating_margin_ttm`; at 2021-09-30 it loses those four and `fcf_margin_ttm`.
- **Recovered values.** Regions Financial Q 2015-12-31 `buybacks` and Kyndryl Q 2021-12-31 `cff` and
  `asset_sale_proceeds` have a derived value again (3 quarters).
- **ServiceNow (0001373715) gains a semi-annual summary at 2011-12-31** (H2 rule below). Royalty
  Pharma 2020-12-31 stays hidden by the unchanged derived-Q4 rule.
- **No other issuer changes**, and the 6 measured multi-9M TTM cases are unchanged.
- **New public names:** `ambiguous_quarters`, `metrics_from_ambiguous` and `AMBIGUOUS`
  (`company_corpus.concepts.quarters`), `AMBIGUOUS` and `AMBIGUOUS_INPUT`
  (`company_corpus.concepts.view`), `PeriodSummary.ttm_ambiguous`; the counter
  `quarters:agreed_within_rounding`. Documented parameters, not public API: `ROUNDING_UNITS` and
  `ROUNDING_CAP` (quarters), `MAX_COMBINATIONS` (`company_corpus.financials`).
- **Metric rows with a None value are not output, except gap rows** (`derived` "ambiguous input").
- **`fundamentals_rows` raises on several entities** in its input rows instead of mixing them.
- Concept gap rows have `value` None: readers summing or charting rows filter on `derived`.

**Second halves (0.5.0, spec 14 section 5.5).** In `hidden_semiannual`, an H2 is hidden as a second
half only when its fiscal year's quarters, filed or derived (any concept), cover it: a `quarterly`
row of the entity starting on the H2's `period_start` and one ending on its `valid_date`. Otherwise
it stays visible, so a reader can infer the missing quarter (H2 - Q3 = Q4). It narrows only the
`second_halves` branch; the filed-quarter-at-that-end and derived-in-a-year-with-a-filed-quarter
rules still apply first. This reverses the chantier 13 ruling that hid a lone H2 of a quarterly
filer without a 9M. On the local corpus one semi-annual summary is added: ServiceNow, 2011-12-31.

## Trailing-twelve-month (TTM) ratios — Bloomberg-aligned

`compute_ttm_derived` + `attach_ttm_metrics` add a `ttm` block so quarterly ratios
match how Bloomberg reports them. Numerators are trailing-12-month flows; the
balance-sheet denominator for ROA / ROE / asset-turnover is a **2-point average**
of the current and year-ago period-end.

```
T12(X)  = sum of the 4 trailing standalone quarters ending at t
          (the unreported fiscal-year-end quarter is derived as Annual − the 9M YTD
          ending 80–100 days earlier; see "FY - 9M fallback" below when several qualify)
AVG(B)  = (B at t + B one year earlier) / 2          # same frequency
PIT(B)  = B at t

roa_ttm              = T12(net_income)      / AVG(assets)            × 100
roe_ttm              = T12(net_income)      / AVG(equity)            × 100   # equity > 0
net/operating/gross/ebitda/fcf_margin_ttm   = T12(flow) / T12(revenue) × 100
asset_turnover_ttm   = T12(revenue)         / AVG(assets)            (x)
net_debt_to_ebitda_ttm = PIT(net_debt)      / T12(ebitda)           (x)
interest_coverage_ttm  = T12(ebitda)        / T12(interest_expense) (x)
```

Annual periods use the fiscal-year value as the flow window. A TTM metric is
omitted when its 4-quarter window is incomplete (early periods) or, for the
averaged metrics, when the year-ago balance is missing — never zero-filled. On the SEC
path the TTM flow series comes from the same selection as the summaries, so a tag
change across taxonomy vintages (e.g. `SalesRevenueNet` → `Revenues`) does not
suppress TTM; the EU and register paths union a concept's points across all its
fallback tags for the same reason.

**Derived quarters.** TTM reads derived Q2/Q3 as ordinary quarters, so a quarterly TTM at
Q2/Q3 of a year-to-date filer is computable; the fiscal year-end quarter stays decided by the Q4
rule (`ytd9` or `sum_of_quarters`), never by the derived Q4 row. Since 0.4.0 a TTM metric whose
value moves or disappears without the derived Q2/Q3 is marked (`ttm_from_derived`), so a derived
Q4 never marks one. See [Derived quarters](#derived-quarters) and [Derived quarters follow-ups
(0.4.0)](#derived-quarters-follow-ups-040).

**FY - 9M fallback (0.5.0).** When several 9M year-to-date values qualify for a fiscal-year-end
quarter (after a merger or a changed calendar), TTM no longer takes "the latest". A lone
qualifying 9M gives Q4 as before. With several:

1. exactly one 9M whose KNOWN start is equal to the fiscal year's known `period_start`: it gives
   Q4 (an unknown start never counts as equal);
2. otherwise (none, or two or more, have that start), the agreement step: over the 9Ms with that
   start when two or more have it, else over all the qualifying 9Ms. If their Q4 values agree
   within the D4 rounding (`ROUNDING_UNITS`, `ROUNDING_CAP`), the one of the earliest 9M end is
   used (no pick: the values agree);
3. otherwise there is no Q4 and the TTM metric is absent.

The 6 measured multi-9M cases keep their values.

**Ambiguous quarters block TTM (0.5.0).** A quarter that is D4-ambiguous is never read by TTM,
neither as a derived Q2/Q3 nor through the fiscal-year-end rule. A TTM metric that would have a
value with some candidate is absent from `ttm` and recorded in `PeriodSummary.ttm_ambiguous` (TTM
key -> the `(concept, period_end)` ambiguous quarters it needs, all of them when none can be
isolated, never an empty tuple); the view turns it into a metric gap row. Every non-annual summary
is marked, semi-annual ones included (their TTM sums the same quarter window). With several
ambiguous inputs every combination is tried, up to `MAX_COMBINATIONS` (64); past
it the key is marked without trying.

**Validation.** This reproduces Apple's published quarterly Return on Assets to
four decimal places: **32.5629** at 2025-12-27 and **34.9060** at 2026-03-28
(`tests/test_ttm.py`).

### Conventions / known limitations

- Negative-EBITDA leverage / coverage multiples (`net_debt_to_ebitda*`,
  `interest_coverage_ttm`) are emitted **as-is** (the multiple may be negative);
  consumers that want Bloomberg's "n.m." filter downstream.
- Returns/averages use reported period-end balances (no intra-period averaging
  beyond the 2-point TTM average).
- When a filer tags pretax income only as a geographic split
  (`...BeforeIncomeTaxesDomestic` + `...Foreign`, no consolidated line — e.g.
  McDonald's), `pretax_income` is reconstructed as their sum (the domestic-only tag
  is never used alone — it would make the tax rate = total tax ÷ US-only pretax).
- `gross_margin` falls back to `(revenue − cost_of_revenue) / revenue` when the
  filer reports cost but no explicit `GrossProfit` line (e.g. Walmart).
- `long_term_debt` captures `LongTermDebtAndCapitalLeaseObligations` (e.g. Comcast) as its
  second tag, after `LongTermDebtNoncurrent`; it bundles capitalised (finance) leases into the debt
  figure, which is debt-like and acceptable when the filer reports debt only in that
  combined form.
- Concepts absent from the IFRS table stay unmapped on the SEC path. Ingestion reads `us-gaap`,
  `ifrs-full` and `dei`, and `tags/ifrs_full.json` is a default table, so an IFRS-only filer is mapped
  for the concepts that table lists; the remaining limit is the set of concepts it does not (see
  `tags/ifrs_full.json`).

**Cross-checked live** against real filings for a 10-issuer basket (Apple, Microsoft,
Alphabet, Berkshire, Comcast, McDonald's, Walmart, Costco, JPMorgan, BofA): net
cash/debt, ROIC, margins, ROE, common-share book value, and the working-capital
cycle all match published values (e.g. Apple net cash ~$34B and CCC ~−71 days;
BofA/JPMorgan common BVPS & tangible BVPS to the dollar; Costco/Walmart CCC ~2–3 days).

## Output

`normalized_rows(entity_id, summary)` flattens a period into queryable rows for
`data/financials/<cik>.jsonl`, emitting `kind="reported"` (raw concepts, with their
source `tag`), `kind="derived"`, and `kind="derived_ttm"` rows; a period with a `restated`
block adds `kind="restated"`, `"restated_derived"` and `"restated_ttm"` rows, whose `currency`,
`accession` and `publication_date` are the restated block's. Every row carries
the 15-key unified identity/provenance base shared across all three pillars:
`entity_id` (CIK value), `id_scheme` (`"cik"`), `lei` (null), `country` (`"US"`),
`currency`, `period_end`, `fy`, `frequency`, `publication_date`, `source` (`"sec"`),
`form`, `accession`, `sic`, `is_financial`, `basis` (null); plus body keys `kind`,
`concept`, `label`, `value`, `unit`, `tag`; reported rows also carry `derived` (the formula
`6M - Q1`, `9M - 6M` or `FY - 9M` of a derived quarter, null for a filed value: every pillar's
reported rows have it, null outside the SEC path); derived rows also carry `derived`
(`"derived input"` when the metric rests on a derived quarter, else null); derived_ttm rows also
carry `derived` since 0.4.0 (`"derived input"` when the TTM value moves or disappears without the
derived Q2/Q3 of its window, else null); derived/TTM rows also carry `sector_relevant`. Reported,
derived and derived_ttm rows (and their restated kinds) carry `broad_definition` (dictionary 3.1.0): the value comes from a
line broader than its concept, or the metric rests on one (see [Curated concepts](#curated-concepts)). All three pillars (SEC, EU/ESEF, register) share this
identity/provenance schema; reported-row `label` values are canonical per concept
across all pillars. `render_summary_html` renders the reported, derived, and TTM
tables as a standalone HTML document.

### `leverage_basis` — register pillar only

Register-financials rows (`data/financials_register/`) carry an extra field,
`leverage_basis`, on the four leverage-derived concepts (`total_debt`,
`debt_to_equity`, `debt_to_assets`, `net_debt`). Its value is `"borrowings"` when
the register exposes real financial borrowings (BE/LU/SK/DK-ESEF), or
`"total_liabilities"` when it exposes only the aggregate liabilities balance as a
gearing proxy (NO/UK/EE/DK-FSA). Finland suppresses these rows entirely (maturity
split absent) and emits no `leverage_basis`. The field is absent on SEC and EU/ESEF
rows (where the XBRL taxonomy always provides explicit debt tags). Consumers
screening leverage across multiple registers must filter or bucket by this field —
`debt_to_equity` from a `"borrowings"` register is not directly comparable to one
from a `"total_liabilities"` register.

See `examples/04_xbrl_financials.py` for a runnable end-to-end example.
