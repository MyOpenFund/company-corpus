# Changelog

## Unreleased

- **`net_income` fallback** (dictionary 2.4.0, Marc's ruling 2026-12-22). New optional tag-table
  key `fallback`: for an annual period the chain leaves empty, `ProfitLoss` minus the NCI line of
  one filing, kept only when it agrees with basic EPS × basic weighted shares (+ preferred
  dividends) of that filing within the EPS rounding, `ProfitLoss` alone does not, and the rounding
  is at most 5% of the value; marked `derived`. Rare by design: no fill in a 757-filer sample. `WeightedAverageNumberOfSharesOutstandingBasic` is
  now ingested (a helper tag), so store batches gain its facts.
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

## 0.6.2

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

## 0.6.1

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
