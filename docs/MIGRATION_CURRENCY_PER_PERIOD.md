# Migration: currency per period and the restated block (dictionary 3.0.0)

What changes for readers of F1 tables and of the store, for issuers that changed presentation
currency, and what to do. Rules: [`FINANCIALS.md`](FINANCIALS.md#currency-per-period-and-the-restated-block-sec-dictionary-300).

## What changes

- **F1 summaries and rows** (`data/financials/<cik>.jsonl`, the HTML summaries): each period's
  values are in the currency of its first publication. Before, F1 kept one issuer-wide currency
  (the most frequent unit) and dropped money in any other, so either the years after a change had
  no money at all (Diageo FY2024-2025) or the years before it showed the restated figures in the
  new currency. Measured on the 673-issuer corpus: 11 periods of 2 issuers go back to their
  first-published currency (CRH 2015-2019, UBS Group 2015-2018); outside the corpus Diageo's USD
  years get their values and Telix, TRX Gold and UBS AG move back too. Single-currency issuers
  are unchanged (two derived quarters gain a value from a tie-break fix).
- **New F1 row kinds**: `restated`, `restated_derived`, `restated_ttm`, for the periods first
  published in another currency than the issuer's latest one. They carry their own `currency`,
  `accession` and `publication_date` (the first filing with the restated figures). A reader of
  `reported` rows sees no new kind, but for the issuers listed above those rows now change
  currency from one period to the next (CRH 2019 EUR, 2020 USD): one that compares or sums
  periods must read `currency` on each row. A reader of every row of a period must tell the
  kinds apart.
- **Store (`fundamentals_concepts` Recipe, label 3.0.0)**: the selection returns one row per
  concept, period **and unit**. A reader of the Recipe rows must pick a currency per period, or
  use `summaries_from_rows` and `fundamentals_rows` (the published series, as F1; restated on
  request with `include_restated=True`). No store batch has been published yet, so no reader
  has seen the old store behaviour in production.
- `PeriodSummary` gains `currency_dropped` and `restated`; `currency` is the period's own.

## What to do

1. Regenerate F1 for the issuers listed above (or the whole corpus, which is idempotent):
   `company-corpus --data-dir <data> xbrl --ciks <ciks> --write`. Rows change only for issuers
   with filings in more than one currency, plus two derived quarters fixed by the tie-break
   (Fifth Third 2019 Q4, NetApp FY2021 Q4).
2. Store readers taking Recipe rows directly: group by `(concept, valid_date, frequency, unit)`,
   or call `summaries_from_rows`.
3. The MCP (`myopenfund-mcp`) goes through `summaries_from_rows` and `fundamentals_rows`: it sees
   the published series unchanged; showing the restated block is its own change.
