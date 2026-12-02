# Filings as Markdown (`filings-markdown`, `refetch`)

`filings-markdown` turns each 10-K (family A1: `10-K`, `10-K405`, `10-KSB`) already listed in the
manifests into one Markdown file cut into sections, ready for a RAG engine. It keeps **only the
Markdown**: the original HTML is never stored, because EDGAR is a permanent archive and
`refetch` gets any original back, checked byte for byte.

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
   `.htm`, `.html` or `.txt`. R pages, XBRL (`.xml`, `.xsd`, `EX-101.*`), graphics, PDFs and the
   index pages are never downloaded.
3. Filings from before EDGAR's per-document folders (before ~2001) list their documents without a
   link: the complete submission `.txt` is downloaded once and split locally.
4. Per issuer, once per run: the submissions JSON, for each filing's acceptance time.

About 11 requests per modern 10-K (measured on Apple, 2006–2026: 98 requests for 11 filings,
18 MB fetched, 4.6 MB of Markdown). At the default 8 requests per second, 17,000 10-Ks take
about 7 hours. A dry run fetches nothing.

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
 "conversion": {"package_version": "0.6.0", "min_word_ratio": 0.98, "ratios": {"aapl-20240928.htm": 0.9972}},
 "accepted_at": "2024-11-01T06:01:36-04:00"}
```

`sections` tile the Markdown with no gap and no overlap; `start`/`end` are Python code-point
offsets, `end` exclusive. `kind` is `item` (every 10-K Item, `Item 1` … `Item 16`), `exhibit`
(named by its EDGAR type, `EX-13`, `EX-10.1`; a repeated type gets `#2`, `#3`) or `other` (text
between Items, named `Other`).

The manifest row then offers the Markdown first (`local_path` = the `.md`, `mime_type` =
`text/markdown`, `sha256` = its hash) and carries as extras `markdown_path`, `markdown_sha256`,
`sections_path`, `sections_sha256`, `accepted_at`, `primary_sha256` (when known) and `sources`,
the inventory of **every** document of the filing: `{seq, type, name, url, sha256, bytes, kept,
reason}`, `kept` = `markdown` or `skipped`. Rows without Markdown are unchanged.

`accepted_at` is EDGAR's acceptance time. The submissions JSON writes it in UTC (`…Z`); it is
stored as that instant in New York time with its offset (`Config.accepted_at_zone`). Old filings
give only a date (`T05:00:00Z` or `T04:00:00Z`, midnight in New York): `accepted_at` is then
null (`Config.accepted_at_midnight_is_placeholder`), never midnight, which would claim the filing
was public earlier than it was.

## Checks and refusals

| Check | Parameter (default) | Outcome |
|---|---|---|
| A document's Markdown has fewer than this share of the source's visible words | `Config.conversion_min_word_ratio` (`0.98`; real 10-Ks measure 0.997–1.000) | the filing is refused |
| An HTML document is larger than this (checked against the index Size before downloading) | `Config.max_html_bytes` (`20_000_000`) | refused, never truncated |
| The primary document is empty, or no primary is found | — | refused |
| An exhibit is empty | — | left out (`kept: skipped`, `reason: empty`) |

A refused filing writes nothing, is named in the error trail (`discovery_errors.jsonl`) with its
reason, and counts as a local refusal of the run (`docs_failed`, exit code per the README).

## Resuming and unattended runs

- A filing whose Markdown and sidecar both match their recorded hashes is skipped with **zero
  requests**. Anything else (a crash between two writes, a truncated sidecar after a freeze) is
  redone. Rerun the same command after any interruption.
- Errors are written to the trail as they happen.
- The run stops after `Config.filings_md_max_consecutive_errors` (`20`) consecutive network or
  unexpected errors (an EDGAR block must not burn the whole run). An issuer whose submissions JSON
  fails counts once; a 404 or an accession missing from the JSON is a named error that does not
  count. The run report's fatal text gives the reason.
- `--progress-every N` (`50`) prints progress to stderr.
- `--write` takes the corpus lock: a second writer fails at once.

## `refetch`

`refetch --doc-id ID [--cik CIK] --out DIR [--name FILE ...]` downloads the documents a filing's
Markdown was made from (or the named ones) and checks each against the sha256 in the manifest
inventory; a mismatch raises and writes nothing of that document. For a split complete
submission, the `.txt` is downloaded, checked, split again, and each part checked. `--out` may
not be inside the corpus data directory. It is read-only on the corpus and takes no lock.
