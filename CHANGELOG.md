# Changelog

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
