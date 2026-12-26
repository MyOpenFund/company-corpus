# Live mode (no store)

`company_corpus.live` reads the SEC on demand and returns, for one issuer, the same rows the
corpus and `store-batches` would build, without an on-disk corpus, a vault or an open-data-store
instance. It is a library API (no CLI command); myopenfund-mcp's no-vault mode is its first
caller.

```
pip install "myopenfund-company-corpus[live]"
```

The `[live]` extra adds the open-data-store contract schemas (same range as `[store]`, without
the writer) and MarkItDown (filing documents). Both are imported on first use: without them,
`issuer_tables` raises `StoreUnavailable` and the document conversion raises
`MarkItDownUnavailable`, each with the `pip install 'myopenfund-company-corpus[live]'` hint.

## API

The names below that myopenfund-mcp imports are part of the declared public surface
([`PUBLIC_API.md`](PUBLIC_API.md)): stable within 0.x, deprecated before removal, and checked by a
contract test.

| Module | Entry points | Requests |
|---|---|---|
| `live.sec` | `SecClient(contact, *, max_rps=5.0, timeout_s=30.0, retries=4, retry_after_max_s=30.0)`, the `SecGet` protocol (`get_bytes(url, *, max_age_s)`), the error taxonomy below | — |
| `live.resolver` | `resolver_rows(sec, *, max_age_s)` (tickers file), `former_name_rows(archive)` | 1 |
| `live.filings` | `fetch_submissions(cik, sec, *, max_age_s, now)`, `list_filings(archive, *, forms, period_from, period_to)` -> `FilingRef` | 1 + pages |
| `live.issuer` | `issuer_tables(cik, sec, *, config, now, positions_from, positions_to, facts_max_age_s, submissions_max_age_s, positions_forms=POSITIONS_FORMS)` -> `IssuerTables` (`entity_observations`, `fundamentals`, `filings`, `filing_statements` as Arrow tables typed by the contracts, `latest_filing`, `counters`) | 2 + pages + 3 per filing |
| `live.issuer` | `statement_positions(archive, sec, *, config, now, accessions=None, period_from=None, period_to=None, forms=POSITIONS_FORMS, on_sec_down="raise", max_schemas=4)` -> `StatementPositions` (`table`: `filing_statements` typed by the contract, `counters`, `selected` accessions, `blind`: accession -> reason): the positions of chosen filings, the same rows and order as `issuer_tables`; `select_filings(archive, *, accessions, period_from, period_to, forms)` gives its selection without a request (to size progress first) | 3 per filing |
| `live.positions` | `filing_positions(ref, sec, *, counters=None, max_schemas=4)`: the FSDS-shaped statement rows of one filing | 3 (+ schemas) |
| `live.documents` | `filing_document(ref, sec, *, max_html_bytes=20_000_000)` -> `FilingDocument` (Markdown + Item `sections`), `html_to_markdown`, `find_sections`, `priority_sections` | 1 or 2 |

`SecClient` keeps no cache: `max_age_s` is a hint for a caching wrapper the caller puts in front
of it (any object with `get_bytes`). Filing files are immutable and always fetched with
`max_age_s=None`; companyfacts, submissions and the tickers file take the caller's TTL.

## The SEC contact

The SEC asks every automated client to declare a contact in its `User-Agent`. `SecClient` takes
it only from the caller: there is no default and no environment variable fallback. A blank
contact, or one with a line break, raises `SecContactMissing` at construction. The contact is
sent in the `User-Agent` and is never logged nor put in an error message.

## Request rate and retries

`max_rps` defaults to 5 requests per second, half the SEC's 10/s ceiling, shared by every thread
using the client and across SEC hosts (`www.sec.gov` and `data.sec.gov` count as one). It is
configurable up to 10 (`Config` refuses more). Transient failures (connection errors, timeouts,
HTTP 429 and 5xx) are retried `retries` times with a jittered exponential backoff. A server
`Retry-After` is honoured up to `retry_after_max_s` (30 s by default; `None` removes the cap);
above it the request fails at once with `SecUnavailable` instead of holding the caller for
minutes. The cap applies to each wait, not to the request: a server answering `Retry-After: 30`
on every attempt still holds a request up to `retries` × 30 s (2 minutes by default). A
non-finite or negative `Retry-After` is ignored (the backoff applies).

## Errors

Every error is a `SecError`, and each keeps a built-in base:

| Error | Base | When | `issuer_tables`, `statement_positions(on_sec_down="blind")` | `statement_positions(on_sec_down="raise")`, the default |
|---|---|---|---|---|
| `SecContactMissing` | `ValueError` | blank contact, at construction | — | — |
| `SecRefused` | `RuntimeError` | 403 "undeclared automated tool" page | propagates (every request would fail) | propagates |
| `SecUnavailable` | `RuntimeError` | connection errors, timeouts, 429, 5xx after the retries; `Retry-After` above the cap | per filing: `positions:fetch_failed`, the filing borrows earlier positions | propagates, with `exc.accession` |
| `SecNotAFile` | `SecUnavailable` | a 200 answer for a positions file that cannot be it: an empty body, an HTML page (from the SEC or a proxy in between: its first tag, after any XML prolog and comments, is `html`, `head`, `body` or an HTML doctype), an XML file that does not start with `<` (text, JSON, compressed bytes), an `index.json` that is not EDGAR's folder listing; `.url` and `.why` hold the URL and the reason | per filing: `positions:fetch_failed`, blind reason `positions:fetch_failed SecNotAFile` | propagates, with `exc.accession` |
| `SecNotFound` | `LookupError` | 404 | a positions file: `positions:no_index` / `no_filing_summary`... (`filing_positions` maps it to "no file"); companyfacts 404 propagates (no XBRL facts) | same |
| `SecHttpError` | `RuntimeError` | any other non-2xx (400, 401, another 403, 410...), after one request; `.status` holds it | per filing: `positions:fetch_failed` | 410 (gone): `positions:fetch_failed`, the filing stays blind; any other status propagates, with `exc.accession` |

`live.sec.is_sec_down(exc)` is that rule: true for `SecUnavailable`, `SecRefused` and a
`SecHttpError` other than 410 (a rate-limit page is a 403 without the "undeclared" words).
`statement_positions` reports every selected filing left without positions in `blind`
(accession -> reason): a fetch failure, a missing positions file (`positions:no_index`...), or
rows that `statement_rows` drops entirely (`statements_dropped:bad_period`...).

`filing_positions` never raises on a missing file or on a filer's malformed XML: it returns `[]`
and counts one `positions:<reason>` (see its module docstring). A 200 answer that is not a filing
file raises `SecNotAFile`: `index.json` and `FilingSummary.xml` are written by EDGAR and no
accepted XBRL file is empty or an HTML page, so such a body is never a property of the filing.
`on_sec_down` decides what follows, as for any `SecUnavailable`: `"raise"` (the default) fails,
`"blind"` leaves the filing blind and says why. XML that starts as XML but does not parse (a
truncated file) stays `positions:malformed`. Filing files are read with `max_age_s=None`
(immutable): a caching `SecGet` that stored such a body must evict `exc.url`, or every later
build fails on that filing. `filing_document` raises
`PrimaryDocumentNotFound`, `UnsupportedDocument` (not HTML, or a `primary_document` holding `/`
or `..`) and `DocumentTooLarge`.

## Output changes in 0.6.1

`html_to_markdown` and `filing_document` (hence the MCP's documents) produce a different
Markdown since 0.6.1, for most real filings to some degree:

* **Blank separators keep their word break.** A whitespace-only inline element (`<b> </b>`,
  `<i>`, `<sup>&nbsp;</sup>`, `<a>` …) or a blank `<div>`/`<p>` becomes a space, and other
  whitespace at an inline element's edge a plain space; MarkItDown used to drop them and join the
  words around them ("changesin", "AMENDMENTNO.3TO"). Measured on the primary 10-Ks of the
  0.6.1 investigation: 4 of 7 changed (AEP 2 lines, AIG 4, General Mills about 7,000 lines in
  each of two years, whose words were split by inline-block `<div>&nbsp;</div>`); SLB, TJX and
  Church & Dwight unchanged. Any document holding such an element changes.
* **XML-incompatible characters** (C0 controls other than tab, newline and carriage return,
  U+FFFE/U+FFFF; raw or as numeric references such as Word's `&#30;`) are mapped right after
  the parse (`CONTROL_CHARACTER_MAP`) instead of failing the conversion with `ValueError`, and an
  attribute whose name holds one is dropped.
* **Surrogate-pair references** (`&#55349;&#56380;`, decimal or hex) are combined into the code
  point they encode (U+1D43C) before the parse, where each half used to become U+FFFD; a lone
  surrogate reference still becomes U+FFFD.

For a caller this means: Item `sections` offsets and anything derived from the Markdown (chunks,
embeddings, cached answers) shift for a filing re-fetched after the upgrade; do not mix offsets
computed before and after 0.6.1 for the same filing. Filings converted earlier keep their joined
words until converted again.

## Costs

* **Cold `fetch_submissions`**: one request for the main submissions file plus one per
  `filings.files` page, made one after the other under the rate cap. An issuer with a long
  history has several pages (the main file holds only its most recent filings), so its first
  call takes several seconds at 5 requests per second before transfer time; the companyfacts
  file of a large issuer is several MB on top. Put a cache in front of `SecClient` for repeated
  calls.
* **Statement positions**: three requests per report filing in the window (`index.json`,
  `FilingSummary.xml`, the `*_pre.xml`), plus one per schema read when the presentation is
  embedded in the `.xsd` (at most `max_schemas`, default 4). A ten-year window of 10-K and 10-Q
  filings is about 120 requests, about 25 s at 5 requests per second.
* **Documents**: the primary document only (plus its filing index when `primary_document` is
  unknown). Documents over `max_html_bytes` (`live.documents.MAX_HTML_BYTES`,
  20 MB by default on the live path and the MCP) are refused before parsing; the batch
  (`filings-markdown`) has its own default, `Config.max_html_bytes` = 64 MB since 0.6.1. Measured on real 10-Ks (eight issuers, 2.0 to 12.9 MB of HTML): 0.6
  to 5.5 s and at most 320 MB peak RSS per document; the 26 MB iXBRL 10-Ks of AEP and AIG: 6 to
  9 s and 420 to 450 MB (over the live cap: pass a larger `max_html_bytes` to convert them);
  a synthetic 27 MB of General Mills' blank-separator layout: 6 to 7 s and 470 MB; that AEP document
  doubled (52 MB): 22 to 23 s and about 730 MB (measured at 0.6.1). The synthetic
  worst case under the former 20 MB cap (nested layout tables) is about 45 s and over 1 GB. Run conversions off the request thread and size the
  cap to the host's memory.
