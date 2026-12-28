# Changelog

All notable changes to company-corpus are recorded here. Versions follow [semantic
versioning](https://semver.org) (0.x: a patch for a fix, a minor for a feature or anything that can
break a user). Every PR adds its lines under `## Unreleased`; the release PR bumps the version,
renames that section `## <version> — <date>` (an em dash) and opens a new, empty `## Unreleased`
above it.

## Unreleased

- **`open-10k import` puts back the original of a text the dataset holds normalised** (`½`, `™`, the
  empty check box, the non-breaking hyphen...), and keeps it only when its hash is the published one:
  9 main documents in 10 are now exact, against 5 in 10. New: `text_restored` in `sources` and the
  sidecar, `restored` in the summary, `Config.open_10k_restore_max_tries` (40). A corpus imported
  before is completed by an ordinary run.
- **The manifest row of a dataset text says whether it is proven and whom to credit**: `text_exact` and
  `attribution`, beside `markdown_source`. Rows of our own conversion do not change.
- **`open-10k compare` is stricter**: at least 9 filings in 10 must hold 98 % of our words
  (`Config.open_10k_compare_min_share`), where a median alone opened the gate. `share_reaching` in
  `compare.json`, in total and by period.
- **`open-10k import` counts the rows it writes without a company name** (`without-name` in the
  summary, `without_name` in the run report), next to `hours-known`.
- **The plan of `open-10k import` names the filings refused by earlier runs** next to the
  company-years without an annual report, and the run report lists them all (`refused_before`).
- `docs/OPEN_10K.md`: a company can have several original reports in one year; finish
  `filings-markdown` before importing into the same corpus; `gate: open` does not cover the lowest
  filings.

## 0.7.0 — 2026-12-27

Annual reports of vanished companies, figures dated and labelled as they were first published, and
open-data-store 0.6. A minor version because readers of F1 rows and of the
`fundamentals_concepts` Recipe may have to change something.

**Upgrading from 0.6.2.**

- **open-data-store 0.6 is required** by `[store]` and `[live]` (`>=0.6.0,<0.7`; 0.6.2 took 0.4.x).
  Its `entity_observations` has a `sic` column, which every identity batch now declares. **Upgrade
  the store to 0.6.0 first**, after publishing what waits in `landing/` with the version that wrote
  it. An older store quarantines the identity batches of this version, and with them the
  `fundamentals` and `filings` batches of an issuer it does not know yet;
  a 0.6.0 store does the same to batches of an older producer. The first publish that states the
  codes is `store-batches --refresh-submissions --write`.
- **Regenerate F1**: `statements --write`, then `xbrl --write`, over the same issuers. Values change
  for issuers that changed currency (`docs/MIGRATION_CURRENCY_PER_PERIOD.md`), whose SIC changed,
  or touched by the debt, lease, SG&A and return on equity fixes below; IFRS filers gain capex.
- **Read `sic`, `is_financial` and `sector_relevant` as possibly null.** A period without a valid SIC
  has an unknown sector; it used to read as "not financial".
- **Direct readers of the Recipe** (dictionary 3.1.0) get one row per concept, period **and unit**:
  group by unit, or call `summaries_from_rows` or `fundamentals_rows`, which already choose.
- **IFRS filers: empty capex values are filled** by a broader line (PP&E with intangibles, investment
  property and other non-current assets), and so are the metrics built on it: free cash flow and its
  margin, capex intensity, total payout, cash conversion, FCF to debt. No value already there
  changed on the 47 filers measured, and US figures are not concerned. Each filled value and each such metric has
  `broad_definition: true`. To keep PP&E-only capex, drop those rows: `not row.get("broad_definition")`
  (a row written before has no such field). `docs/FINANCIALS.md`, "Curated concepts".
- **Callers of `live.positions.filing_positions`** can meet `SecNotAFile`, a 200 answer that is not the
  file asked for; `live.sec.is_sec_down` counts it as the SEC being down.
- **Rebuild** `sp500.jsonl` and universes made from decimal CIKs or European ISINs (see below).
- Files next to the manifests may appear as `<file>.corrupt`: lines set aside, reported by `verify`.

**Changes.**

- **IFRS capex takes the combined purchase line, flagged as a broad definition** (TASK-63,
  dictionary 3.1.0). `capex` (ifrs-full) falls back on the PP&E, intangibles, investment property
  and other non-current assets line when no PP&E-only line answers, whatever the position or
  filing. A tag table entry may list `broad_tags`; every value such a tag gives carries the new
  `broad_definition` field (selection rows and the `fundamentals_concepts` Recipe, view concept
  rows, summary values, corpus `reported` rows; OR of the inputs in a derived quarter), and so do
  the metrics and TTM values resting on it (`metrics_from_broad`, `PeriodSummary.ttm_from_broad`,
  corpus `derived`/`derived_ttm` rows, view metric rows, `(broad definition)` in the HTML). A
  broad line differing from the PP&E-only one is no `conflict`. `cfo` is unchanged (the reported
  total). Blind set: 22 empty values filled (20 within 1%), 160 capex
  values added across 851 summaries, all flagged; none changed, none re-dated, no `conflict`
  changed.
- **A held-back filing no longer dates a period** (2026-12-23 review, finding 2). When the currency
  guard holds a filing back (EUR, USD, EUR), the period takes the next filing's values in its own
  currency but kept the held-back filing's `publication_date` and `accession`: values first filed a
  year later were dated a year early. The published series is now dated by its first filing with
  money in its own currency, on F1 and the store alike; a share count dates a period only from such
  a filing, so a filing whose currency did not settle, or that gives the period no dictionary money
  (single-currency issuers too), no longer dates it either. No filing is held back on the 673-issuer
  corpus and the 90 foreign filers measured (`HOLD_BACK_ISOLATED`); unsettled dating filings were
  not counted. The corpus was not re-run for this change: a period dated by such a filing moves to
  its first filing with money in its currency (later, never earlier). The migration note now says
  that `reported` rows of the listed issuers change currency between periods.
- **A 200 answer that is not a filing is an error** (2026-12-23 review, rule 3, Marc's yes on
  2026-12-26). `filing_positions` raises the new `SecNotAFile` (a `SecUnavailable`) when the SEC,
  or a proxy in between, answers 200 for a positions file with an empty body, an HTML page (its
  first tag, after any XML prolog and comments), an XML file that does not start with `<` (text, JSON,
  compressed bytes), or an `index.json` that is not EDGAR's folder listing. Before, such a filing
  counted `positions:malformed` and `statement_positions(on_sec_down="raise")` returned normally
  without its positions; it now fails with `exc.accession` and `exc.url`.
  `on_sec_down="blind"` and `issuer_tables` leave it blind as `positions:fetch_failed
  SecNotAFile`. XML that starts as XML but does not parse stays `positions:malformed`. A caching
  `SecGet` that stored such a body must evict `exc.url`.
- **`open-10k`: annual reports from an open dataset, vanished companies included** (TASK-198,
  `docs/OPEN_10K.md`). Reads the KL3M EDGAR 10-K dataset (ALEA Institute, CC BY 4.0), pinned to a
  commit and checked by hash, and writes each filing as `filings-markdown` does. `index`, `import`
  (dry run by default) and `compare` (against our own texts, before mixing). An SEC text is never
  replaced; the hour of filing is never invented. New: `FilingRecord.markdown_source` (shown on a
  dataset row only), `company_corpus.known_at.filing_known_at`, the vocabulary value
  `kl3m_edgar_10k`. Existing rows do not change.
- `completeness` no longer counts an amended periodic report (`10-K/A`) as the report itself (no
  such row existed before `open-10k`).
- **A SIC code is four ASCII digits.** `entity_observations.sic` and F1's per-filing SIC no longer
  accept full-width or other Unicode digits (`\d` matched them), which the store's `sic_code`
  check refuses: one such code would have quarantined a whole identity batch. F1's fallback to
  today's code (submissions JSON) is checked the same way (`normalize_sic`): an empty, `0000` or
  invalid code now leaves the period's sector unknown (`sic`, `is_financial` null) instead of
  reading as not financial. `_is_financial` reads ASCII digits only.
- **F1 SIC point in time** (TASK-178): each period's `sic` (and `is_financial`, the sector flags)
  is the SIC of the filing that dates it, from `sub.txt` (kept on every statements row as `sic`),
  else of the issuer's latest earlier bulk filing; never a later code.
  `Config.f1_sic_fallback` (`current`, the default and the earlier behaviour, or `unknown`) for
  periods with neither; a restated block takes the code of its own first filing. **F1 values
  change** for issuers whose SIC changed (9% of a five-year sample, 55 of 5,054 crossing the
  financial range): run `statements --write` over the F1 run's issuers to rebuild their statements
  files, then regenerate F1 (docs/FINANCIALS.md § Financial-sector flagging).
- **`sic` for `entity_observations`** (TASK-6), the column open-data-store 0.6.0 declares. Stated
  as of the submissions archive's fetch day (EDGAR gives the current code only), with one more CIK
  row at that day when the current name is older (also stating an absent code, so a code that
  disappears ends); counters `sic_missing`, `sic_malformed`, `sic_undatable`. A replay of published
  archives would not fill the new column on rows the store already holds: refresh them once.

**Breaking for direct readers of the `fundamentals_concepts` Recipe (dictionary 3.0.0).** F1
currency per period (TASK-62; docs/FINANCIALS.md, migration note
`docs/MIGRATION_CURRENCY_PER_PERIOD.md`).

- **Each period keeps the currency of its first publication.** F1 no longer filters an issuer's
  money to one issuer-wide currency: each filing's money is in its own currency, the selection
  keeps one row per concept, period and unit, and a period's values are in the currency of the
  first filing carrying its flows. A translation into a new presentation currency never replaces
  a value as first published; a restatement in the same currency still does.
- **One-time change back (Marc, 2026-12-22).** Where the new currency was the issuer's majority,
  F1 published the years before the change in the new (restated) currency. Measured old against
  new on the 673-issuer corpus: **11 F1 periods of 2 issuers** go back to their first-published
  currency (CRH 2015-2019 EUR, UBS Group 2015-2017 and three quarters of 2017-2018 CHF); their
  former values move to the restated block. On the store path 3 periods of the same 2 issuers
  (the store took the latest vintage in any currency). On 157 more issuers (S&P 500 members since
  2000 and foreign filers outside the corpus), 4 more filers changed currency: Diageo (FY2024-25
  and its half-years, which had no money value, now have their USD values; its GBP years show
  GBP per-share values, where the USD comparative's EPS was published before), Telix 2022-2024
  AUD, TRX Gold FY2019-20 CAD, UBS AG 2018 Q2 CHF.
- **Restated block.** A period first published in another currency than the issuer's latest one
  carries `PeriodSummary.restated`: the filer's own figures for it in the latest currency, with
  their own first filing and date (never an FX conversion); F1 rows of kinds `restated`,
  `restated_derived`, `restated_ttm`; an HTML table "Restated by the filer in <currency>". In the
  corpus: CRH and UBS Group (7 periods).
- `PeriodSummary.currency_dropped`: concepts with a value only in another currency than the
  period's (none in the corpus; TRX Gold and Telix outside it: 3 periods).
- TTM and averages are computed inside one currency; around a change they read the other
  currency's periods only through comparatives known on the summary's own publication date (the
  first year after a change averages with the filer's own comparative, else stays empty).
- A filing whose currency differs from both neighbours' is held back as a convenience
  translation (`HOLD_BACK_ISOLATED`; none on the 830 issuers measured).
- `fundamentals_rows` outputs the published series only; `include_restated=True` adds the
  restated rows (kinds `restated_concept`, `restated_metric`). `coverage()` counts the latest
  annual period in its published currency.
- **One value with two starts keeps the earlier start.** A filing giving one tag and period the
  same value twice (starts 1 and 2 January) no longer leaves the choice to the engine's row
  order: Fifth Third 2019 Q4 and NetApp FY2021 Q4 gain a derived net income.
- Single-currency issuers (671 of the 673 corpus issuers): F1 and store summaries unchanged but
  for the two tie-break gains above (store: none); `f1_coverage` unchanged on the corpus.

Other changes:

- **One live entry point for the statement positions** (TASK-66). `live.issuer.statement_positions`
  builds the `filing_statements` table of chosen filings of an issuer (a report-date window, or
  named accessions) with the same rows and order as `issuer_tables`, and returns the selected
  accessions and why a filing has no positions. By default it fails when the SEC is down
  (`live.sec.is_sec_down`: unavailable, refused, or an HTTP error other than 410) instead of
  leaving the filing blind; `on_sec_down="blind"` is `issuer_tables`' behaviour. The MCP can
  drop its own chain of `filing_positions`, `acceptance_times` and `statement_rows`, which are
  deprecated once it has; `select_filings` gives the same selection without a request, to size
  progress before the fetch. `blind` also lists a filing whose rows `statement_rows` drops
  entirely (`statements_dropped:bad_period`...). `issuer_tables` is unchanged (output frozen by
  a golden test).

- **A 13F without a filing date no longer stops the ownership run** (TASK-52.3). Comparing the
  missing date with the 2023-01-03 cutover raised, and the issuer's parsed rows and every issuer
  after it were lost. Its `value_unit` now comes from the submission header's `FILED AS OF
  DATE`, else from the reporting quarter where that settles it (a quarter from 2022-12-31 on is
  in dollars), else `unknown`, never a guess that may be 1000x off. The 13F text summary names
  the unit, as the HTML does. The cutover itself was checked against the SEC rule: it keys on
  the filing date, amendments of earlier quarters included (Form 13F FAQ Q62 and Q36), as the
  code did.
- **A torn line is set aside, not erased** (TASK-52.3, deep review DI-M2). The readers skip a
  line of a manifest, F1 index or table that does not parse, so one torn line cannot take down
  an issuer; the next rewrite of that file then dropped it for good. It is now appended, as
  found, to `<file>.corrupt` (durably) just before the rewrite (a save, a table merge, an F1
  prune), and reported by `verify` as `quarantined-lines`. Manifest and F1 index saves also
  count them in `SaveStats.quarantined` (printed as `quarantined=N`, or `would-quarantine=N` in
  a dry run, when not zero); table merges and the prune are counted only by `verify`. A read
  alone, a dry run or a save that changes nothing moves nothing.
- **Manifests, F1 indexes and tables are written durably by default** (DI-M3): file then
  directory flushed to stable storage around the atomic rename, as `filings-markdown` already
  did. `Config.durable_records=False` turns it off; artefacts rebuilt from a stored
  submission keep the plain atomic write.
- **Error texts of a run report are cut between words** (300 characters for a sample, 500 for a
  fatal), with " …" where they stop: a sample no longer ends with half of a host, an address or a
  path.
- **`debt_components` adds `LineOfCredit` and `OtherBorrowings`** (dictionary 2.3.0, Marc's
  ruling 2026-12-22). A sum holding a drawn credit line or other borrowings takes no current
  debt found only in a note (`SHORT_TERM_HOLDING_LINE_TAGS`), so it is not counted twice. BXP
  FY2025 total debt 16,609 m (its term loans included).
- **A sum reads the latest filing with a non-zero line.** A later 10-Q repeating only an undrawn
  credit line no longer replaces the 10-K's debt lines (Urban Edge FY2025: 1,607 m, not 0); a sum
  of zero lines only stays 0.

Chantier 9 leftovers (dictionary 2.2.0; docs/FINANCIALS.md).

- **`total_debt_incl_leases` counts finance leases once.** A finance-lease line is added only when
  the debt build behind `total_debt` does not already hold it (lease-inclusive US-GAAP debt tags,
  module constants `LEASE_INCLUSIVE_*_TAGS`). Target FY2025: 20,290 m instead of 22,403 m.
- **`sga_expense` prefers the SG&A total.** New optional tag-table key `rank` (`statement_first`,
  the default, or `chain_first`, refused on a `sum` entry); `sga_expense` is `chain_first`, so a
  G&A line on the face no longer beats the SG&A total in a note (Applied Materials FY2025: 1,768 m
  instead of 910 m). `sga_ratio` moves with it. A derived quarter of a `chain_first` concept pairs
  inputs of one tag only (counter `quarters:mixed_tags`).
- **`debt_components` adds `ConvertibleDebt`** (BXP FY2025 total debt 15,812 m instead of
  14,836 m).
- The dictionary version is 2.2.0: the `fundamentals_concepts` Recipe label changes with it.

Fixes of the December reviews that had no entry here (#38 to #41).

- **S&P 500 history is read from the page it moved to.** `build-universe --equity-index sp500` found
  no change table, wrote today's members as if they were the history, and exited 0. A missing
  table is now an error and the file stays as it was. A removed member takes the CIK of its
  ticker only when today's holder has the same name, and a build without removed members no longer
  replaces a file that has some. A company that changed ticker stays in the file as current (META, CB,
  BKR and WTW were lost).
- **Return on equity takes preferred dividends off once** (Truist FY2025: 7.63 %, not 7.12 %).
- **A CIK read as a decimal is itself**: `320193.0` gave `0003201930`. Other decimals and more than ten
  digits are refused.
- **A European ISIN is not read as an American CUSIP**; such rows were grouped on their first digits
  (TotalEnergies and Air Liquide became one).
- **`requests_per_second` must be finite and within (0, 10].** 0, a negative value or NaN switched the SEC
  throttle off.
- **`filings-markdown --write` checks MarkItDown before its first request.**
- **European pillar (experimental).** A source that failed reads `source-error` in the coverage file,
  no longer `no-documents`; expect more such rows. Italian issuers are matched without their legal
  form, unless both names state one and they differ; German ones on a whole word; an issuer's own tag no longer replaces the IFRS figure; a
  Danish group with minority interests passes the balance check, and a filing it drops counts as
  `unbalanced`, no longer `no-financials`; the UK current period keeps the
  longest duration; a partly downloaded document is kept, with its error.

## 0.6.2 — 2026-12-04

Concurrent downloads for `filings-markdown` (docs/FILINGS_MARKDOWN.md § Workers).

- **`filings-markdown --workers N`** fetches and converts N filings at once (threads;
  `Config.filings_md_workers`, **default 4**, an int within 1–16). EDGAR latency bounded the
  sequential run (about 1.8 of the 8 allowed requests per second over the 2016–2026 10-Ks);
  workers overlap that wait on the same request budget. Measured on 25 large recent 10-Ks
  (118 MB fetched): 80.5 s → 49.6 s with 4 workers (×1.6), the conversions (CPU, one Python
  interpreter) then bounding the run. `--workers 1` is the sequential run, byte for byte at the
  same version (the sidecar records `conversion.package_version`, so 0.6.1 and 0.6.2 sidecars
  differ there). **The default changes the throughput of every run that does not pass the
  option** (`markdown_universe(workers=None)` reads the Config too); the output is the same. A
  fetcher passed to `markdown_universe` with several workers must be thread-safe
  (`Fetcher(config, thread_safe=True)`, better the new
  `company_corpus.filings_md.pipeline.sec_run_fetcher(config, workers=N)`), else `ValueError`:
  **an existing call with a plain `Fetcher(config)` and no `workers` now raises** (the default is
  4); add `thread_safe=True` or `workers=1`.
- **One SEC budget for the whole run.** All workers share one thread-safe fetcher: the spacing
  of `Config.requests_per_second` (default 8, never above the SEC's 10) holds across threads,
  with one User-Agent; retries and `Retry-After` stay per request (a retry waits its turn in the
  same throttle). Every `*.sec.gov` host is one throttle bucket (`www.sec.gov` and
  `data.sec.gov` were spaced separately, so the two hosts could together exceed the budget;
  measured: 11 requests in one second with 4 workers). One submissions JSON per issuer per run,
  even when several of its filings are in flight.
- **One writer.** Workers only fetch and convert; the main thread alone writes the Markdown and
  sidecars, saves manifests, appends to the error trail and counts. Memory stays bounded: at most
  N filings in flight (their documents, each up to `max_html_bytes`) plus up to 2N finished
  results (Markdown and sidecar) waiting for the writer.
- **Same semantics, in completion order.** Skip, `--limit` (counts the filings handed to a worker)
  and dry run (never starts a worker) are decided before a filing is submitted. The stop after
  `filings_md_max_consecutive_errors` counts errors in completion order, then stops submitting,
  cancels the queued filings and writes those in flight; a failed write or Ctrl-C does the same
  before the run stops, and a second Ctrl-C gives up the in-flight results (each worker stops at
  its next request). Finished results are written at every filing walked, so an abort is noticed
  during a stretch of up-to-date filings too. An issuer listed twice is written before its second
  pass. Trail rows and manifest saves follow completion order; manifests end identical (a
  manifest is rewritten in its own order).
- **Run report:** the summary line and `details.filings_markdown` add `workers` and wall time
  (`wall_seconds`); `requests` is counted under a lock. The progress line is unchanged (its
  counters are the filings written so far).

## 0.6.1 — 2026-12-03

Fixes from the first `filings-markdown` run over the 2016–2026 10-Ks (docs/FILINGS_MARKDOWN.md).

- **XML-incompatible characters** (C0 controls, U+FFFE/U+FFFF; raw or as numeric references
  such as Word's `&#30;` non-breaking hyphen and `&#x1f;` optional hyphen) no longer fail the
  whole filing with `ValueError: All strings must be XML compatible`: they are mapped right after
  the HTML parse (`live.documents.CONTROL_CHARACTER_MAP`), before both word counts and the
  Markdown. Affects `html_to_markdown` and `filing_document` too.
- **Blank separators keep their word break.** A whitespace-only `<b>`/`<i>`/`<sup>`/`<a>`… or a
  blank `<div>`/`<p>` becomes a space, and other whitespace at an inline element's edge a plain
  space: MarkItDown dropped them and joined the words around them (General Mills' 10-Ks: word
  ratio 0.64 → 1.000; exhibits at 0.975–0.979 → 1.000). This changes the output of
  `html_to_markdown` and `filing_document` too (the live path, the MCP): any document with
  such an element converts differently, which is most real filings to some degree (4 of the 7
  primary 10-Ks measured: a few lines for AEP and AIG, thousands for General Mills). Section
  offsets and chunks of a re-fetched filing shift; Markdown converted before 0.6.1 keeps its
  joined words until re-converted (`filings-markdown --overwrite`). See docs/LIVE.md.
- **The batch's `max_html_bytes` defaults to 64 MB** (`Config.max_html_bytes`, used by
  `filings-markdown`; was 20 MB), admitting the 22–26 MB iXBRL 10-Ks of large issuers (AEP, AIG: 6–9 s, 420–450 MB
  peak RSS each). The live path keeps 20 MB (`live.documents.MAX_HTML_BYTES`, the default of
  `filing_document` and `html_to_markdown`, used by the MCP).
- **An exhibit that fails conversion is left out, not its filing.** `too_large`,
  `low_word_ratio` and `replacement_chars` on a non-primary document now skip it: its `sources`
  entry says `kept: skipped` with the `reason` (and `ratio` or `replacement_chars`), the sidecar
  lists it under `conversion.skipped`, and the run counts `exhibits_skipped` by reason (summary
  line and run report, with the list of `{doc_id, name, reason}`), one warning row per exhibit
  goes to the error trail (`status: exhibit_skipped`), and `filings-markdown
  --only-skipped-exhibits` re-converts only the filings holding such an exhibit (the retry after
  a converter fix). The primary document still refuses the filing, and so does any other row
  typed as the filing's form (a primary split over several rows).
- **Two floors on exhibit loss** (Config parameters): an exhibit whose type matches
  `exhibit_refuse_types` (default `("EX-13",)`, prefix match: `EX-13`, `EX-13.1`) refuses the
  filing on `too_large`/`low_word_ratio`/`replacement_chars` as a primary does; and a filing
  whose left-out exhibits hold more than `max_exhibit_loss_share` (default `0.10`) of its source
  words (bytes for an exhibit never parsed) is refused with reason `exhibit_loss`, except that
  exhibits of `exhibit_loss_exempt_types` (default `("EX-10", "EX-4")`, never `EX-101.*`) do not
  count toward it (still left out, visible and retried; `exhibit_refuse_types` wins). The sidecar
  records the counted `exhibit_loss_share`, the three parameters, and each left-out exhibit's
  own `share` (`share_unit`, `counted`) in `conversion.skipped`.
- **Surrogate-pair references are combined** before the HTML parse (`&#55349;&#56380;` →
  U+1D43C): the parser made two U+FFFD of each (PPL's EX-4 formulas: 792). Lone surrogate
  references still become a counted U+FFFD. Live path included.
- **`replacement_chars` counts only the U+FFFD we introduce.** A U+FFFD the HTML source writes
  itself (`&#65533;`, `&#xFFFD;`, or a literal one after a strict decode; Pulte's OCR'd
  signature line) is no longer counted: it is marked before the conversion and restored in the
  Markdown (`filings_md.convert.mark_written_replacements`), so one written in a comment, an
  attribute or hidden content never hides a U+FFFD we made.
- A conversion error that is not a refusal names the document (trail URL and message prefix).

Refused and failed filings are not up to date: the next `filings-markdown --write` retries them.
