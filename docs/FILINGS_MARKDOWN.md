# Filings as Markdown (`filings-markdown`, `refetch`)

`filings-markdown` turns each 10-K (family A1: `10-K`, `10-K405`, `10-KSB`) already listed in the
manifests into one Markdown file cut into sections, ready for a RAG engine. It keeps **only the
Markdown**: the original HTML is never stored, because EDGAR is a permanent archive and
`refetch` gets any original back, checked byte for byte.

`--write` converts with MarkItDown, which only the `[live]` extra installs
(`pip install "myopenfund-company-corpus[live]"`): without it the run stops before its first
request with `MarkItDownUnavailable` and a non-zero exit. A dry run does not need it.

```bash
company-corpus --data-dir DATA --contact you@example.com filings-markdown --ciks 320193 --forms A1            # dry run
company-corpus --data-dir DATA --contact you@example.com filings-markdown --ciks 320193 --forms A1 --years 2016-2026 --write
company-corpus --data-dir DATA --contact you@example.com refetch --doc-id <doc_id> --cik 320193 --out /tmp/originals
```

## What it fetches

For each filing, in order:

1. The filing index page (`<accession>-index.htm`): the one EDGAR page that gives each
   document's type. Every row of every table is read (Document Format Files and Data Files).
2. The **text documents** only: the primary document and every exhibit whose name ends in
   `.htm`, `.html` or `.txt`. A document's name and URL come from its link's `href` (inside the
   filing folder; the `/ix?doc=` viewer prefix removed), not from the link text: some pages show
   `0001.htm` for `0000732717-01-000019-0001.htm`. R pages, XBRL (`.xml`, `.xsd`, `EX-101.*`), graphics, PDFs and the
   index pages are never downloaded.
3. Filings from before EDGAR's per-document folders (before ~2001) list their documents without a
   link: the complete submission `.txt` is downloaded once and split locally.
4. Per issuer, once per run: the submissions JSON, for each filing's acceptance time.

About 11 requests per modern 10-K. At the default 8 requests per second, 17,000 10-Ks take
about 7 hours. A dry run fetches nothing. Measurements (real EDGAR, 2026-12):

| Sample | Filings | Outcome | Requests | Fetched | Markdown | Time |
|---|---|---|---|---|---|---|
| Apple, 2006–2026 | 11 | all converted | 98 | 18 MB | 4.6 MB | — |
| Old era, 1994–2008 (mixed issuers) | 30 | 29 converted, 0 refused; ratios 0.989–1.000 | 270 | 47 MB | 17 MB | 2 min |
| Eval issuers (MSFT, GOOGL, AMZN, META, ORCL), FY2022–26 | 25 | 0 refused | 249 | 118 MB | 13.0 MB (median 498 KB) | 76 s |

How each document is read:

- `.htm`/`.html`: HTML, converted with MarkItDown. EDGAR serves each exhibit (and may serve a
  primary) inside its per-document `<DOCUMENT><TYPE>…<SEQUENCE>…<FILENAME>…<DESCRIPTION>…<TEXT>`
  wrapper: only the body inside it is converted (a byte slice, so its own `<meta charset>`
  holds), never the pseudo-tags nor the `<title>` they push into the body. The inventory
  sha256 stays that of the bytes as fetched. Filings converted before the wrapper was stripped
  (2026-12) carry its lines under each exhibit heading: rerun with `--overwrite` to re-convert
  them (their Markdown hash changes).
- `.txt` fetched by URL: decoded with the fetcher's charset rule (declared charset, else strict
  UTF-8, else the header default, ISO-8859-1), as the complete submission is. Old per-document
  `.txt` files carry EDGAR's `<DOCUMENT><TYPE>…<TEXT>` wrapper: when the body inside it opens an
  HTML document (`<!doctype html`, `<html`, `<head`, `<body`), that body is converted as HTML.
- Parts of a split complete submission: HTML when the body opens an HTML document (same
  openers), else text. `<TABLE> <S> <C>` (the EX-27 layout) is text, never HTML.
- Text keeps its words verbatim; its newlines are normalised to `\n`.
- HTML characters XML cannot hold (C0 controls but tab, newline and carriage return; U+FFFE,
  U+FFFF), raw or as numeric references, are mapped right after the parse
  (`live.documents.CONTROL_CHARACTER_MAP`): Word's non-breaking hyphen U+001E becomes `-`, its
  optional hyphen U+001F nothing, U+000B/U+000C a space, the others nothing. Before 0.6.1
  they failed the whole filing (`ValueError: All strings must be XML compatible`).
- Blank separators keep their word break: a whitespace-only `<b>`/`<i>`/`<sup>`/`<a>`… or a
  blank `<div>`/`<p>` becomes a space, and other whitespace at an inline element's edge
  (`&nbsp;`) a plain space. MarkItDown dropped them and joined the words around them
  (General Mills' 10-Ks, whose words are split by inline-block `<div>&nbsp;</div>`, measured 0.64
  before 0.6.1).
- A conversion error that is not a refusal names the document (its URL in the trail, its name
  before the message), not only the filing's index page.

## What it writes

Under the record's raw directory (`raw/<cik>/A1/<year>/`), atomically and durably (fsync, and
`F_FULLFSYNC` on macOS):

- `<doc_id>.md`: the primary document, then each exhibit under a heading `# <TYPE> — <description>`.
- `<doc_id>.sections.json`, the sidecar (schema 1), **the interface with the RAG engine**:

```json
{"schema": 1, "title": "Apple Inc. 10-K for the period ended 2024-09-28, filed 2024-11-01",
 "form": "10-K",
 "sections": [{"name": "Item 1A", "kind": "item", "start": 21000, "end": 107769, "source": "aapl-20240928.htm"}],
 "sources": [{"name": "...", "type": "10-K", "description": "...", "url": "...", "sha256": "...", "bytes": 1503900}],
 "conversion": {"package_version": "0.6.1", "min_word_ratio": 0.98, "ratios": {"aapl-20240928.htm": 0.9972},
                "exhibit_loss_share": 0.0, "max_exhibit_loss_share": 0.1, "exhibit_refuse_types": ["EX-13"], "exhibit_loss_exempt_types": ["EX-10", "EX-4"],
                "skipped": [{"name": "a10-kexhibit4109282024.htm", "type": "EX-4.1", "reason": "low_word_ratio", "ratio": 0.975, "share": 0.012, "share_unit": "words", "counted": false}]},
 "accepted_at": "2024-11-01T06:01:36-04:00"}
```

`sections` tile the Markdown with no gap and no overlap; `start`/`end` are Python code-point
offsets, `end` exclusive. Read the files as UTF-8 with `newline=""` (no newline translation), or
the offsets shift; the Markdown holds `\n` newlines only. `conversion` also records
`missing_words_tolerance`, `max_replacement_chars`, `exhibit_loss_share` (the **counted**
share of the filing its left-out exhibits hold, exempt types excluded, always a float, `0.0`
when none; see the exhibit loss check below), `max_exhibit_loss_share`,
`exhibit_refuse_types`, `exhibit_loss_exempt_types`, and `skipped`: the exhibits left out
(`name`, `type`, `reason`, plus `ratio` for `low_word_ratio` and `replacement_chars` for
`replacement_chars`, and its own `share` of the filing with its `share_unit`, `words` or
`bytes`, and `counted`, false for an exempt type; `[]` when none; all absent from sidecars written before 0.6.1). `kind` is `item` (every 10-K Item, `Item 1` … `Item 16`), `exhibit`
(named by its EDGAR type, `EX-13`, `EX-10.1`; a repeated type gets `#2`, `#3`) or `other` (text
between Items, named `Other`).

The manifest row then offers the Markdown first (`local_path` = the `.md`, `mime_type` =
`text/markdown`, `sha256` = its hash) and carries as extras `markdown_path`, `markdown_sha256`,
`sections_path`, `sections_sha256`, `accepted_at` (written as `null` when unknown, on a Markdown
row only), `primary_sha256` (when known) and `sources`, the inventory of **every** document of
the filing: `{seq, type, name, url, sha256, bytes, kept, reason}`, `kept` = `markdown` or
`skipped`; `reason` is set on an exhibit left out (`empty`, `too_large`, `low_word_ratio`,
`replacement_chars`, see below), with `ratio` or `replacement_chars` when measured, and null
otherwise; `sha256` is set for every document that was fetched (the complete submission
included; an exhibit left out as `too_large` by its index Size is not fetched). Rows without Markdown are unchanged.

The parts of a split complete submission (before ~2001) have an **empty `url`**: they have no
URL of their own, their source is the complete submission (the `.txt` row of the same
inventory, `kept: skipped`). A consumer that needs a source URL for such a part falls back to
the row's `document_url` or to that complete submission URL; `refetch` downloads the `.txt` and
splits it again. The inventory sha256 of a split part is the sha256 of its text encoded back
with the charset the `.txt` was decoded with: the part's original bytes when the decode was
lossless (otherwise a deterministic re-encoding, which `refetch` still verifies; a part whose
decode lost bytes holds U+FFFD and is refused, see the threshold below). Those bytes are what an
HTML part is converted from, so its own `<meta charset>` holds.

`accepted_at` is EDGAR's acceptance time. The submissions JSON writes it in UTC (`…Z`); it is
stored as that instant in New York time with its offset (`Config.accepted_at_zone`). Old filings
give only a date (`T05:00:00Z` or `T04:00:00Z`, midnight in New York): `accepted_at` is then
null (`Config.accepted_at_midnight_is_placeholder`), never midnight, which would claim the filing
was public earlier than it was.

## Checks and refusals

| Check | Parameter (default) | Outcome |
|---|---|---|
| A document's Markdown has fewer than this share of the source's visible words **and** more than `conversion_missing_words_tolerance` words are missing | `Config.conversion_min_word_ratio` (`0.98`; real 10-Ks measure 0.997–1.000) and `Config.conversion_missing_words_tolerance` (`20`: an absolute tolerance, so a short EX-31 at 0.989 is not refused) | primary: the filing is refused (`low_word_ratio`); exhibit: left out (`kept: skipped`, `reason: low_word_ratio`, `ratio`) |
| A document's Markdown holds more than this many U+FFFD **introduced by our decoding or parsing**: bytes the charset rule could not decode, or one the HTML parser makes from a NUL byte, `&#0;`, an out-of-range or a lone surrogate numeric reference (a high-surrogate reference immediately followed by a low one, `&#55349;&#56380;`, is combined into its code point before the parse, on the live path too: PPL's EX-4 math held 792 of them). The word ratio cannot see them: a text's is 1.0 by construction, an HTML's compares two texts that carry the same ones. **Not counted** (since 0.6.1): a U+FFFD an HTML source writes itself, `&#65533;` or `&#xFFFD;` (any case, leading zeros), and a literal U+FFFD (UTF-8 `EF BF BD`) when the document decodes strictly as UTF-8, declared or not (Pulte's EX-10 writes `&#65533;` in an OCR'd signature line); a literal one in a body the fetcher decoded (`.txt`, SGML part) or after the windows-1252 fallback is counted, since it may be a loss. Written ones are not subtracted but **marked**: replaced by a private-use character absent from the document before both word counts and the conversion, then restored to U+FFFD in the Markdown. So a visible written U+FFFD stays in the Markdown, one in a comment, an attribute or hidden content goes with it, and none can hide a U+FFFD we made. `0` fails closed on the counted ones: check the `replacement_chars` refusals of a pilot run over older years before the full run | `Config.conversion_max_replacement_chars` (`0`) | primary: the filing is refused (`replacement_chars`); exhibit: left out (`reason: replacement_chars`, `replacement_chars` = the count) |
| An HTML document is larger than this (checked against the index Size before downloading) | `Config.max_html_bytes` (`64_000_000`, 20 MB before 0.6.1; the batch only: the live path and the MCP keep `live.documents.MAX_HTML_BYTES` = 20 MB; the 22–26 MB iXBRL 10-Ks of AEP and AIG convert in 6–9 s at 420–450 MB peak RSS, a synthetic 27 MB of General Mills' blank-separator layout in 6–7 s at 470 MB, the AEP document doubled (52 MB) in 22–23 s at 730 MB) | never truncated. Primary: the filing is refused (`too_large`) before any download; exhibit: left out (`reason: too_large`), not downloaded when its index Size says so |
| An exhibit of one of these types fails `too_large`, `low_word_ratio` or `replacement_chars` | `Config.exhibit_refuse_types` (`("EX-13",)`: the annual report incorporated by reference; matched on the index row's type, any case, as a prefix followed by the end or anything but a digit: `EX-13`, `EX-13.1`, `EX-13A`, `EX-13 (a)`, not `EX-130`; each prefix must end with a letter or digit (`EX-` is refused), duplicates are dropped; `()` for none) | the filing is refused with that reason, as for a primary (the message ends `(EX-13.1: Config.exhibit_refuse_types)`); such an exhibit too large by its index Size refuses before any download. An empty one is still left out |
| The exhibits left out hold more than this share of the filing. Each counts by its source words over all text documents' source words; one whose words were never counted (`too_large`: not parsed, maybe not downloaded) counts by its bytes over all text documents' bytes (as fetched; the index Size for one not downloaded); the shares add up. An empty exhibit counts 0, and so does an exhibit of `Config.exhibit_loss_exempt_types` (`("EX-10", "EX-4")`: material contracts and instruments, often long next to a short 10-K wrapper — Pulte 0000822416-26-000007 lost an EX-10 holding 0.556 of the words to one U+FFFD, PPL 0000922224-21-000006 an EX-4 at 0.246; matched like `exhibit_refuse_types`: `EX-10` matches `EX-10`, `EX-10.11` and `EX-10A`, never `EX-101.*`; `()` exempts none): it is still left out, visible and retried, but cannot refuse its filing. `exhibit_refuse_types` wins over the exemption | `Config.max_exhibit_loss_share` (`0.10`; within [0, 1]) | the filing is refused (`exhibit_loss`); the message names each document with its reason and share (`exhibits left out hold 0.142 of the filing > max_exhibit_loss_share=0.1: ex10.htm (low_word_ratio, 0.142 by words)`). The counted share is recorded in the sidecar as `conversion.exhibit_loss_share` when written, and each left-out exhibit's own share (exempt or not) in `conversion.skipped` |
| The primary document is empty, or no primary is found | — | refused |
| An exhibit is empty | — | left out (`kept: skipped`, `reason: empty`) |

The **primary** is the first row typed as the filing's form (else the lowest-sequence text
document). Any other row typed as the form (a primary split over several rows typed `10-K`) is
treated as the primary too: its failure refuses the filing, never leaves it out, except when it
is empty (nothing is lost: it is left out, `reason: empty`, and notified like any exhibit). Every other text
document is an **exhibit**.

A refused filing writes nothing, is named in the error trail (`discovery_errors.jsonl`) with its
reason, and counts as a local refusal of the run (`docs_failed`, exit code per the README). It
is not up to date, so the next `filings-markdown --write` tries it again (as it does a filing
that failed with an error).

An exhibit left out is not a refusal: the filing is written without it (no section, not in the
sidecar's `sources`). Before 0.6.1 any `too_large`, `low_word_ratio` or `replacement_chars`
exhibit refused the whole filing. It is visible in three places:

1. the inventory: its manifest `sources` entry (`kept: skipped`, `reason`, `bytes`, and `ratio`
   or `replacement_chars`) and the sidecar's `conversion.skipped`;
2. the run: `exhibits skipped: <reason>=<n>` under the summary line; in the run report,
   `details.filings_markdown.exhibits_skipped` (by reason), `exhibits_skipped_total` and
   `exhibits_skipped_items` (`{doc_id, name, reason}` for each, one list per run like
   `no_items_doc_ids`);
3. the error trail: one warning row per exhibit, written once its filing is saved,
   `{"source": "filings_md", "status": "exhibit_skipped", "level": "warning", "reason", "cik",
   "accession", "context": <doc_id>, "document": <exhibit name>, "url", "error": <message>}`
   (`grep exhibit_skipped discovery_errors.jsonl`). It is not counted as a failure of the run.
   The trail is append-only: an exhibit that still fails is appended again on each
   `--only-skipped-exhibits` or `--overwrite` pass, so consumers dedupe on
   `(accession, document)` (the latest row wins).

**Retrying left-out exhibits** after a converter fix:
`filings-markdown --write --only-skipped-exhibits` (plus the usual `--ciks`/`--forms`/`--years`)
selects only the filings whose inventory has an exhibit left out for `too_large`,
`low_word_ratio` or `replacement_chars` (an empty exhibit is not retried), re-fetches and
re-converts them even though they are up to date, and walks no other filing. An exhibit that now
converts goes back into the Markdown (`kept: markdown`); one that still fails stays left out and
is reported again. A refused filing needs no flag: every run retries it.

A filing whose Markdown has no Item section at all (a layout the Item rules do not recognise)
is still written, and counted: `no-items=` on the summary line, `details.filings_markdown.no_items`
and `no_items_doc_ids` in the run report.

## Resuming and unattended runs

- A filing whose Markdown and sidecar both match their recorded hashes is skipped with **zero
  requests**. Anything else (a crash between two writes, a truncated sidecar after a freeze) is
  redone. Rerun the same command after any interruption.
- Errors are written to the trail as they happen.
- Each manifest save is durable (fsync; `F_FULLFSYNC` on macOS), and the run reads manifests
  strictly, never as a silent "no record" that the next save would rewrite from almost nothing:
  - an existing manifest that is empty (0 bytes or whitespace only, which can be legitimate) is
    skipped for its issuer, with a warning on stderr, counted as `empty-manifests=` and listed
    in `details.filings_markdown.empty_manifest_ciks`;
  - a non-empty manifest with a line that is not a record (truncated by a freeze) is an error
    of that issuer only: named in the trail, counted in `errors=`, not counted toward the
    consecutive-error stop, and the run goes on. Restore the file from a backup or snapshot,
    then rerun.
- `--limit N` caps the filings fetched; the ones it leaves are counted (`left-by-limit=`).
- `--overwrite` re-converts filings that are already up to date (same durable writes; the
  original HTML is still never stored). `--only-skipped-exhibits` re-converts only the filings
  with an exhibit left out (see above).
- The run stops after `Config.filings_md_max_consecutive_errors` (`20`) consecutive network or
  unexpected errors (an EDGAR block must not burn the whole run). An issuer whose submissions JSON
  fails counts once; a 404 or an accession missing from the JSON is a named error that does not
  count. The run report's fatal text gives the reason.
- `--progress-every N` (`50`) prints progress to stderr.
- `--write` takes the corpus lock: a second writer fails at once.

## Workers

`--workers N` (default `Config.filings_md_workers`, `4`; an int within 1–16) fetches and
converts N filings at once. EDGAR latency bounds a sequential run (about 1.8 requests per second
of the 8 allowed over the 2016–2026 10-Ks, Python at a quarter of one core): the workers overlap
that wait on the same budget. The gain stops where the budget or the conversions (CPU, one Python
interpreter: the threads take turns) bound the run; on 25 large recent 10-Ks (118 MB fetched),
4 workers took 49.6 s against 80.5 s (×1.6, 5.2 requests per second). `--workers 1` is the
sequential run, byte for byte at the same package version (sidecars record
`conversion.package_version`).

- **One SEC budget.** The workers share one fetcher (`Fetcher(thread_safe=True)`): the spacing
  of `Config.requests_per_second` (default 8, at most the SEC's 10 per second, which is per user
  and IP) holds across threads, under one User-Agent, and every `*.sec.gov` host is one bucket
  (`www.sec.gov` documents and `data.sec.gov` submissions JSON share the budget; before 0.6.2
  each host had its own). Retries and `Retry-After` stay per request; a retry goes through the
  same throttle. Raising the workers past the point where the budget is used gains nothing. The
  workers share one `requests.Session` (GETs only; urllib3's connection pool is thread-safe).
  A program calling `markdown_universe(..., fetcher=..., workers=N > 1)` must pass a fetcher
  that says `thread_safe` (`Fetcher(config, thread_safe=True)`; better
  `sec_run_fetcher(config, workers=N)`, which also buckets every `*.sec.gov` host together),
  else `ValueError`. Because the default is 4 workers, an existing call with a plain
  `Fetcher(config)` and no `workers` now raises: add `thread_safe=True` or `workers=1`.
  `sec_run_fetcher` is `company_corpus.filings_md.pipeline.sec_run_fetcher`.
- **One writer.** Workers only fetch and convert. The main thread alone writes the Markdown and
  sidecars, saves the manifests, appends to the error trail and keeps the report; the corpus lock
  is unchanged and every write stays atomic and durable.
- **Bounded memory.** At most N filings are in flight, each holding its documents (up to
  `max_html_bytes` each, as a sequential run holds one filing's), plus up to 2N finished results
  (Markdown and sidecar) waiting for the writer: 2N filings at most are submitted and not yet
  written.
- **Order.** Filings are submitted in the sequential order (issuer by issuer, newest first) and
  written as they complete. Skips, `--limit` (it counts the filings handed to a worker) and dry
  runs (no worker starts) are decided before submitting. The trail rows and manifest saves follow
  completion order; the files written, the manifests and the counters are those of a sequential
  run. An issuer's submissions JSON is fetched once per run, even with several of its filings in
  flight (its failure counts once toward the stop). Finished results are written at every filing
  walked, skipped ones included. An issuer listed twice is written in full before its second
  pass, so that pass skips (or, with `--overwrite`, redoes) what a sequential run would.
- **Stopping.** The consecutive-error stop counts in completion order; it stops submitting,
  cancels the queued filings (never fetched) and writes those in flight before the run ends. A
  failed write or Ctrl-C does the same, then stops the run with that error. A second Ctrl-C
  while the in-flight filings are being written gives them up: each worker stops at its next
  request (that filing ends as an error, not written), and the run ends once the requests
  already sent, or the conversion under way, return (each bounded by its timeout and retries). A filing whose results were not
  written is redone by the next run, as after any interruption.
- **Report.** The summary line ends with `workers=N wall=Ts`; `details.filings_markdown` gives
  `workers` and `wall_seconds`. The progress line is unchanged: its counters are the filings
  written so far, a few behind the filings walked.

## `refetch`

`refetch --doc-id ID [--cik CIK] --out DIR [--name FILE ...]` downloads the documents a filing's
Markdown was made from (or the named ones) and checks each against the sha256 in the manifest
inventory; a mismatch raises and writes nothing of that document. For a split complete
submission, the `.txt` is downloaded, checked, split again, and each part checked. `--out` may
not be inside the corpus data directory. It is read-only on the corpus and takes no lock.
