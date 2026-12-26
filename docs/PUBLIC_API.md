# Public API

The names below are the public surface of company-corpus: what other MyOpenFund code may import.
Until now that was myopenfund-mcp only; the list is the surface as used by myopenfund-mcp
`4ad0f28` (its 0.4.0 release, `git grep company_corpus` over `src/`), plus the fundamentals view
of 0.4.0 (`company_corpus.concepts.view`, extended in 0.5.0 with gap rows), which the MCP adopts
in its own chantier.

**Promise.** Each name stays importable at the path below, and keeps accepting the calls listed in
the table, within 0.x. A name is deprecated in one release before it is removed or its call
changes. Everything else is internal: a module's `__all__` or a name without a leading underscore
does not make it public.

**Guard.** `tests/contract/test_public_api.py` imports every name of the table, checks that its
signature still accepts the calls the MCP makes (the keyword names and the number of positional
arguments, read from the MCP's call sites), and checks that its list equals this table. A refactor
that would break the MCP fails company-corpus CI; adding a name to the surface means adding it to
both.

**Flag `frozen (Marc, 2026-12-01)`.** These names look like implementation details (the concept
selection, the statement and positions builders, the id helpers the MCP uses to rebuild what the
producer writes). Marc froze them for 0.x on 2026-12-01. The positions step the MCP chains by hand
(`filing_positions`, `acceptance_times`, `statement_rows`) now has one live entry point,
`live.issuer.statement_positions` (TASK-66), with `live.sec.is_sec_down` as the one rule for
"the SEC is down". `issuer_tables` stays public, the one-shot form. The three others get a
`DeprecationWarning` in the first minor after the MCP release that adopts `statement_positions`,
and are removed one minor later.

| module | name | kind | why the MCP uses it | flag |
|---|---|---|---|---|
| `company_corpus.config` | `Config` | class | the corpus rules its store and live sources read (`Config()`, `Config(contact="")`; reads `store_report_forms`) | |
| `company_corpus.concepts.selection` | `run_selection` | function | the concept selection of one issuer's facts and positions (`run_selection(facts, positions)`), store and live sources | frozen (Marc, 2026-12-01) |
| `company_corpus.concepts` | `store_summaries` | module | imported once at source start so a missing extra fails early | |
| `company_corpus.concepts.store_summaries` | `summaries_from_rows` | function | one issuer's period summaries from the selection (`company`, `sector_known`, `vintages`, `q4_rule`: `"ytd9"` or `"sum_of_quarters"`) | |
| `company_corpus.concepts.store_summaries` | `concept_catalog` | function | the concept catalogue of `companies_fundamentals` (valid concept keys, labels) | |
| `company_corpus.concepts.store_summaries` | `metric_catalog` | function | the metric catalogue of `companies_fundamentals` (valid metric keys) | |
| `company_corpus.concepts.quarters` | `with_derived_quarters` | function | adds the derived quarters to the selection in `companies_fundamentals` | |
| `company_corpus.concepts.quarters` | `hidden_semiannual` | function | the 6-month period ends hidden from `companies_fundamentals` | |
| `company_corpus.concepts.quarters` | `metrics_from_derived` | function | marks the metrics resting on a derived quarter | |
| `company_corpus.concepts.quarters` | `FORMULA_Q2` | constant | the MCP's own hiding rule keeps derived Q2s only (replaced by the view at adoption) | |
| `company_corpus.concepts.quarters` | `ambiguous_quarters` | function | 0.5.0: the ambiguous quarters (competing derivations that disagree) with their candidates, which `with_derived_quarters` leaves out | |
| `company_corpus.concepts.quarters` | `metrics_from_ambiguous` | function | 0.5.0: marks the point-in-time metrics that would have a value with a candidate of an ambiguous quarter | |
| `company_corpus.concepts.quarters` | `AMBIGUOUS` | constant | 0.5.0: the `derived` marker of an ambiguous quarter | |
| `company_corpus.concepts.view` | `fundamentals_rows` | function | 0.4.0: the fundamentals view (concept and metric rows), replaces the MCP's assembly at adoption | |
| `company_corpus.concepts.view` | `DERIVED_INPUT` | constant | 0.4.0: the marker of a metric resting on a derived quarter in the view's rows | |
| `company_corpus.concepts.view` | `KIND_CONCEPT` | constant | 0.4.0: the view's `kind` of a concept row | |
| `company_corpus.concepts.view` | `KIND_METRIC` | constant | 0.4.0: the view's `kind` of a metric row | |
| `company_corpus.concepts.view` | `AMBIGUOUS` | constant | 0.5.0: the `derived` of a concept gap row (an ambiguous quarter: no value, its `candidates`) | |
| `company_corpus.concepts.view` | `AMBIGUOUS_INPUT` | constant | 0.5.0: the `derived` of a metric gap row (no value; `ambiguous_inputs` points to the ambiguous quarters it needs) | |
| `company_corpus.live.sec` | `SecClient` | class | the SEC client of the no-vault mode (`SecClient(contact, max_rps=, timeout_s=, retries=)`) | |
| `company_corpus.live.sec` | `SecGet` | protocol | the type of the SEC access; the MCP's disk cache implements `get_bytes(url, *, max_age_s)` | |
| `company_corpus.live.sec` | `SecContactMissing` | exception | mapped to the MCP's `SEC_CONTACT_MISSING` error code | |
| `company_corpus.live.sec` | `SecRefused` | exception | mapped to `SEC_REFUSED` | |
| `company_corpus.live.sec` | `SecUnavailable` | exception | mapped to `SEC_UNAVAILABLE` | |
| `company_corpus.live.sec` | `SecHttpError` | exception | mapped to `BACKEND_UNAVAILABLE`; its `status` is read by the filings indexer | |
| `company_corpus.live.sec` | `SecNotFound` | exception | a 404: unknown CIK, or one filing left blind | |
| `company_corpus.live.sec` | `SecNotAFile` | exception | a `SecUnavailable` (so mapped to `SEC_UNAVAILABLE`): a 200 answer for a filing file that cannot be it (empty, an HTML page, an XML file that does not start with `<`, an `index.json` that is not EDGAR's listing); `url` and `why` hold the URL and the reason (also its `args`); a caching `SecGet` must evict `url` | |
| `company_corpus.live.sec` | `is_sec_down` | function | the one rule for "the SEC is down, a blind filing could change a figure" (not called by the MCP yet) | |
| `company_corpus.live.issuer` | `statement_positions` | function | the `filing_statements` table of chosen filings (a window or accessions), failing when the SEC is down (not called by the MCP yet) | |
| `company_corpus.live.issuer` | `StatementPositions` | class | its result: `table`, `counters`, `selected`, `blind` | |
| `company_corpus.live.issuer` | `select_filings` | function | the filings `statement_positions` takes, without a request: sizes the MCP's progress before the fetch (not called by the MCP yet) | |
| `company_corpus.live.issuer` | `issuer_tables` | function | the issuer's tables built live from SEC (`IssuerTables`: `fundamentals`, `filing_statements`...) | frozen (Marc, 2026-12-01) |
| `company_corpus.live.issuer` | `POSITIONS_FORMS` | constant | the forms that carry statement positions | |
| `company_corpus.live.filings` | `fetch_submissions` | function | the issuer's submissions archive | |
| `company_corpus.live.filings` | `list_filings` | function | the issuer's filings (`FilingRef`), by form and report-date window | |
| `company_corpus.live.filings` | `FilingRef` | class | one filing; the store source builds it from the `filings` dataset by keyword | |
| `company_corpus.live.filings` | `ARCHIVES` | constant | the EDGAR archive URL template, to rebuild a `FilingRef.url` from the store | frozen (Marc, 2026-12-01) |
| `company_corpus.live.filings` | `cik_to_path_int` | function | the CIK as EDGAR writes it in archive URLs, same purpose | frozen (Marc, 2026-12-01) |
| `company_corpus.live.filings` | `source_doc_id` | function | the producer's `doc_id` of a filing, when the store row has none (5 positional arguments) | frozen (Marc, 2026-12-01) |
| `company_corpus.live.positions` | `filing_positions` | function | the statement positions of one filing, fetched for the requested period only | frozen (Marc, 2026-12-01) |
| `company_corpus.opendata.statements` | `statement_rows` | function | turns those positions into `filing_statements` rows, as the producer does | frozen (Marc, 2026-12-01) |
| `company_corpus.opendata.submissions` | `acceptance_times` | function | the acceptance instants `statement_rows` needs | frozen (Marc, 2026-12-01) |
| `company_corpus.live.resolver` | `resolver_rows` | function | the ticker and CIK resolver rows (SEC tickers file) | |
| `company_corpus.live.resolver` | `former_name_rows` | function | an issuer's former names, from its submissions archive | |
| `company_corpus.live.documents` | `filing_document` | function | a filing's primary document as Markdown with Item sections (the RAG indexer's loader) | |
| `company_corpus.live.documents` | `FilingDocument` | class | the loader's return type; the indexer reads `sections` | |
| `company_corpus.live.documents` | `priority_sections` | function | the Item sections indexed first for a form | |
| `company_corpus.live.documents` | `all_items_rules` | function | 0.6.0: the section rules of a form with every Item named (`filings-markdown`; the default rules are unchanged) | |
| `company_corpus.filings_md` | `filing_title` | function | 0.6.0: the title written on every chunk, the format the no-vault MCP uses (`"<company> <form> for the period ended <period>, filed <filed>"`; `"<company> <form>, filed <filed>"` when the period is unknown) | |
| `company_corpus.filings_md` | `refetch_sources` | function | 0.6.0: a filing's originals downloaded again, checked against the manifest inventory (`docs/FILINGS_MARKDOWN.md`) | |
| `company_corpus.filings_md` | `RefetchMismatch` | exception | 0.6.0: raised by `refetch_sources` when a download's bytes differ from the recorded hash | |

Not imported but relied on (no import, so outside the contract test): the `q4_rule` values
`"ytd9"` and `"sum_of_quarters"` (`company_corpus.financials.Q4Rule`, written out in the MCP's
config), the `IssuerTables` attributes, `FilingRef`'s fields, `PeriodSummary`'s fields
(`period_end`, `frequency`, `publication_date`, `accession`, `derived`, `ttm`; from 0.5.0
also `ttm_ambiguous`, TTM key -> the `(concept, period_end)` ambiguous quarters it needs) and the
selection row keys. The MCP pins `myopenfund-company-corpus[live]>=0.4.0,<0.5`: to adopt 0.5.0
(the view with its gap rows, this declared surface) it must lift that cap to `<0.6`. The live
API's options are documented in [`LIVE.md`](LIVE.md).

`ROUNDING_UNITS`, `ROUNDING_CAP` (`company_corpus.concepts.quarters`) and `MAX_COMBINATIONS`
(`company_corpus.financials`) are documented parameters, not public API: see
[`FINANCIALS.md`](FINANCIALS.md).
