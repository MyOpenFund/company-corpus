# Annual reports from an open dataset (`open-10k`)

`filings-markdown` gets a 10-K from the SEC, one company at a time. `open-10k` reads annual reports
from a free public dataset instead, for any list of companies, vanished ones included, and writes
them in the same form: Markdown, sections sidecar, manifest row. Each one says where its text comes
from.

**Source and credit.** [KL3M EDGAR 10-K](https://huggingface.co/datasets/alea-institute/kl3m-data-edgar-10-k),
KL3M Data Project, ALEA Institute, licence [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/):
384,186 filings, 1993 to September 2026, 92 files, 31 GB. The filings are the companies' own. We
change the presentation only: tokens decoded to text, line breaks normalised, sections located.
Paper: Bommarito, Bommarito and Katz, *The KL3M Data Project*, arXiv 2504.07854.

```bash
company-corpus --data-dir DATA open-10k import --members members.csv            # plan only
company-corpus --data-dir DATA open-10k import --members members.csv --write    # one file at a time
company-corpus --data-dir DATA open-10k compare --against OTHER_CORPUS          # against our texts
```

`members.csv` has a `cik` column, and optionally `name` and `quarter` (ISO date). `--ciks` takes a
plain list. No request goes to the SEC, and requests to Hugging Face carry no contact.

## What a reader must know

- **The hour of filing is not in the dataset.** `accepted_at` is null, unless an SEC submissions
  archive on disk has it (`--submissions-from DATA_DIR`). A time that cannot be real (midnight,
  EDGAR closed, a day before the filing date, except an evening after 17:30 at
  most 7 days before) is not used. An hour already in a row is never removed. `company_corpus.known_at.filing_known_at(record)` gives the moment a
  filing may be used and its basis: `acceptance`, or `filing_day_end`, 23:59:59 New York on the
  filing day, never before the real time.
- **`text_exact: false` means normalised text.** The dataset publishes the hash of each original
  text. Ours matches it exactly, or does not: the publisher's card says it stores the text after Unicode
  normalisation (NFKC). That cause cannot be proven text by text, only that the text is stable
  under it. In such a text `5½` reads `51⁄2`, and a superscript `¹` reads `1`, glued to the
  figure before it. **Do not read figures from such a text.** `conversion.fraction_slashes` counts
  the `⁄`. About half of the main documents since 2004 are in this case, few before 2001.
- **Amendments are rows too** (`sec_form` ends in `/A`), often a few pages. The year's annual report
  is the row whose form does not end in `/A`. A company can have several such rows in one year
  (a depositor named in the filing of each of its trusts, a late filer): do not assume one.
- **Exhibit 13 is imported** with the main document (`Config.open_10k_exhibit_types`): until the
  mid-2000s many companies kept their management discussion there, and Item 7 of the main document
  only points to it. The other exhibits are listed in `sources`, not imported. Our SEC conversion
  holds every text exhibit: compare sections, not whole files.
- **10-KSB forms have no Items**: their numbering is not the 10-K's.
- **The dataset has holes** (Microsoft's 10-K of July 2020). The plan lists the company-years
  without an annual report.

## Origin of a text

`FilingRecord.markdown_source` is `sec` (our conversion) or `kl3m-data-edgar-10-k@<commit>`; the
manifest row shows it in the second case. It is read from `sources`, where each document has
`dataset`, `text_sha256` (the published hash) and `text_exact`; `sha256`, the hash of the SEC's
original bytes, is null because we never saw them, so `refetch` refuses such a row. `provenance`
(`kl3m_edgar_10k`) says how the row was found, and a later `discover` changes it: use
`markdown_source`.

**Our text always wins.** A filing converted from the SEC is never touched (`held`). A row without
text is left alone (`held-without-text`), unless `--fill-existing`. `filings-markdown` skips a dataset
text; `filings-markdown --overwrite` replaces it. So finish `filings-markdown` before importing into
a corpus that will convert its own filings.

## How it works

1. **Index.** The identifier columns of the 92 files, read remotely once (about 130 MB; 2 to 5
   minutes), into `DATA/open_10k/<commit>/index/`. A dry run does this too: it writes nothing in the
   corpus itself.
2. **Plan**, from the index alone: found, held, to write, files needed, holes.
3. **Import**, one data file at a time: free space, download, size and SHA-256 checked, each index row
   checked against the file, texts proven, filings written, rows saved, file deleted (`--keep-files`
   keeps it; a copy already in `files/` is used if its hash is right).

Rerun the same command after any interruption: a filing counts as done only once its row is saved.
Files with nothing left to write are not downloaded. `--files 5,9`, `--limit N` or
`--years 1999-2008` (a year or a range) cut a run in parts.

A document that cannot be proven refuses its filing: `unknown_token`, `not_utf8`,
`length_mismatch`, `hash_mismatch`, `empty`; `no_primary` and `split_across_files` come from the
plan. Each is in `discovery_errors.jsonl` (`source: open_10k`). Exit codes: 0; 3 when a data file
could not be read (its filings wait for the next run); 1 when the run stopped (three such files in a
row, or an index that does not match: delete `index/`). A filing the plan itself refuses is named by
every run, and is a failure of the first one only: once in the error trail, it is just counted.

An hour or a name that arrives later in the SEC archive reaches the rows only with `--overwrite`.

## Compare before mixing

`compare` reads the filings held in both corpora and changes none (it writes its report, by default
under `DATA/open_10k/`): share of our words found in the dataset's main
document and the reverse, Items on each side, filing dates. `compare.csv` has one line per filing,
`compare.json` the summary by period. The gate is open (exit 0) when every filing could be read and holds words, no
date differs, and the median share of our words found reaches
`Config.open_10k_compare_min_recall` (0.98). `gate: open` does not cover the lowest filings: read
`tenth_lowest_ours_found`, given by period in `compare.json`.

## Measured (2026-12-26)

824 filings of S&P 500 members since 2007, from three files (1998–2000, 2004–2005, 2024–2025), and
125 filings of 20 companies, half of them gone from the index, from seven files:

| | |
|---|---|
| Refused | 0 |
| Without any Item | 45 of 824 (amendments included) |
| Size | about 350 KB a filing |
| Time | 14 to 18 s a file once downloaded, 4 cores |
| Memory | 0.95 GB at most |
| `verify --hash` | 0 findings |
| Against [EDGAR-CORPUS](https://huggingface.co/datasets/eloukas/edgar-corpus), another extraction of the same reports, 105 filings of 1998–2005 | median share of its words found: 0.999; 101 filings at 0.98 or more |
