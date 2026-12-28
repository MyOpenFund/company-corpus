"""Runtime configuration for the bottom-up corpus builder.

Parallels ``cb_corpus.config.Config``. The defaults bake in SEC EDGAR
fair-access compliance: a declared ``User-Agent`` carrying a contact address and
a per-host request rate at or below the SEC's published limit of 10 requests per
second.

Set ``contact`` (or the ``COMPANY_CORPUS_CONTACT`` env var) before any live
crawl -- the SEC asks for a real contact in the User-Agent. There is no default
contact: if neither is set, the User-Agent carries only the tool name and no
email address is sent.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .taxonomy import FormType

# SEC fair-access program: no more than 10 requests/second per requester.
# We default to a comfortable margin under that ceiling.
SEC_MAX_REQUESTS_PER_SECOND = 10.0
_DEFAULT_RPS = 8.0
#: The most ``filings-markdown`` workers (``Config.filings_md_workers``): more threads would only
#: wait on the shared SEC budget (``requests_per_second``).
MAX_FILINGS_MD_WORKERS = 16


#: The annual report forms of the open 10-K dataset (never 20-F nor 40-F).
DEFAULT_OPEN_10K_FORMS: tuple[str, ...] = (
    "10-K", "10-K405", "10-KSB", "10KSB", "10KSB40", "10-KT", "10KT405")


def _default_contact() -> str:
    # No hardcoded default: an unset env var means no contact is sent at all.
    return os.environ.get("COMPANY_CORPUS_CONTACT", "")


#: Manifest fields only the download and render phases can produce. A discovery
#: record leaves them empty by construction, so the manifest merge carries the
#: stored value forward instead of letting a second ``discover --write`` erase
#: every download pointer and hash the corpus already had (DI-C1). Not a
#: generic "carry forward anything empty": a name legitimately corrected to ""
#: or a withdrawn ``period_of_report`` must still be clearable.
STICKY_MANIFEST_FIELDS: tuple[str, ...] = (
    "submission_path", "submission_sha256", "primary_sha256", "primary_path", "text_path",
    "pdf_path", "markdown_path", "markdown_sha256", "sections_path", "sections_sha256", "accepted_at",
    "sources",
)

#: The vault ``documents`` contract (chantier 4, spec §2 Q3): which stored artefact a manifest
#: row offers the RAG as its ``local_path`` (and ``mime_type``), first set pointer wins. The
#: engine does not read HTML, so the choice is between the rendered PDF (keeps a table's rows
#: together on a page) and the cleaned text (always produced by a download). ``markdown`` is the
#: lean filing conversion (``filings_md``): first, since a record with no ``markdown_path``
#: falls through to the pdf/text choice unchanged.
VAULT_ARTIFACT_KINDS: tuple[str, ...] = ("markdown", "pdf", "text")
DEFAULT_VAULT_ARTIFACT_PREFERENCE: tuple[str, ...] = ("markdown", "pdf", "text")

#: Taxonomy families whose records are vault documents, written to ``manifest/`` (spec §2 Q2).
#: Family F (XBRL period summaries) is never one: its values are latest-filed, not
#: point-in-time, so it lives in its own index (``derived/f1/``) and cannot be configured in.
DEFAULT_VAULT_FAMILIES: tuple[str, ...] = ("A", "B", "C", "D", "E")

#: Duration bands of ``store-batches`` (chantier 8, spec §4), in days = end - start + 1,
#: chosen in fiscal weeks and measured on the 672 local companyfacts (2026-11-01):
#: quarterly 12-16 weeks (4-4-5 and 12-12-12-16 calendars), semiannual 24-28 weeks,
#: annual 52-53 weeks / calendar year, and the 9-month year-to-date (36-40 weeks). A band
#: whose label is not an open-data-store frequency is a drop reason; a duration in no
#: band is dropped as ``odd_duration`` (monthly, stubs, 10-KT transition periods). The F1
#: engine keeps its own, wider bands (``concepts.summaries.F1_DURATION_BANDS``).
DEFAULT_DURATION_BANDS: tuple[tuple[str, int, int], ...] = (
    ("quarterly", 81, 115),
    ("semiannual", 165, 199),
    ("ytd9", 245, 285),
    ("annual", 360, 374),
)

#: Forms whose facts are financial reports. companyfacts also carries proxy statements: their
#: pay-versus-performance table tags net income, sometimes at the wrong scale, and it would replace
#: the 10-K's figure (measured 2026-11-06 on 672 issuers: 259 proxies, 177 changes over 1%).
#: An allow-list, so that an unknown form is held back and counted, never published by default.
DEFAULT_REPORT_FORMS: tuple[str, ...] = (
    "10-K", "10-K/A", "10-Q", "10-Q/A", "10-KT", "10-KT/A", "10-QT", "10-QT/A",
    "20-F", "20-F/A", "40-F", "40-F/A", "6-K", "6-K/A", "8-K", "8-K/A",
)

#: Balance sheet totals cross-checking each filing's reporting currency, as full tags, one set per
#: taxonomy. Frozen after a first publish (tests/opendata/published_derivations.json).
DEFAULT_CURRENCY_ANCHOR_TAGS: tuple[str, ...] = (
    "us-gaap:Assets", "us-gaap:Liabilities", "us-gaap:StockholdersEquity",
    "us-gaap:LiabilitiesAndStockholdersEquity",
    "ifrs-full:Assets", "ifrs-full:Liabilities", "ifrs-full:Equity",
    "ifrs-full:EquityAndLiabilities",
)

#: EDGAR state/country codes of foreign business addresses -> ISO 3166-1 alpha-2, for
#: ``entity_observations.country``. Source: SEC "EDGAR State and Country Codes". A code not
#: listed gives country null, counted ``country_unknown`` in the run report: extend this
#: table (or ``Config.edgar_country_codes``) rather than guess.
DEFAULT_EDGAR_COUNTRY_CODES: dict[str, str] = {
    # Canadian provinces and the federal level
    "A0": "CA", "A1": "CA", "A2": "CA", "A3": "CA", "A4": "CA", "A5": "CA", "A6": "CA",
    "A7": "CA", "A8": "CA", "A9": "CA", "B0": "CA", "Z4": "CA",
    "C3": "AU",  # Australia
    "D0": "BM",  # Bermuda
    "E9": "KY",  # Cayman Islands
    "F4": "CN",  # China
    "I0": "FR",  # France
    "2M": "DE",  # Germany
    "K3": "HK",  # Hong Kong
    "L2": "IE",  # Ireland
    "L3": "IL",  # Israel
    "M0": "JP",  # Japan
    "Y7": "GG",  # Guernsey
    "Y8": "IM",  # Isle of Man
    "Y9": "JE",  # Jersey
    "N4": "LU",  # Luxembourg
    "P7": "NL",  # Netherlands
    "U0": "SG",  # Singapore
    "V8": "CH",  # Switzerland
    "X0": "GB",  # United Kingdom
}


#: The families ``vault_families`` may list: every taxonomy family but F.
_VAULT_FAMILY_CHOICES: tuple[str, ...] = tuple(
    dict.fromkeys(ft.family for ft in FormType if ft.family != "F"))


@dataclass
class Config:
    """Paths, networking, and politeness knobs for a corpus run."""

    data_dir: Path = Path("./data")
    contact: str = field(default_factory=_default_contact)

    # Networking / fair access.
    requests_per_second: float = _DEFAULT_RPS
    timeout: float = 30.0          # connect/read inactivity timeout
    download_timeout: float = 120.0  # hard deadline for a single body download
    max_retries: int = 3           # retries with exponential backoff (2**n s)
    verify_tls: bool = True        # disable only behind a trusted SSL-inspection proxy

    # Storage behaviour.
    store_full_submission: bool = True  # keep the complete-submission .txt
    store_primary_doc: bool = True      # decompose + keep the primary document
    store_clean_text: bool = True       # extract RAG-ready plaintext

    # Convergence behaviour (chantier 3).
    sticky_manifest_fields: tuple[str, ...] = STICKY_MANIFEST_FIELDS
    replace_tables: bool = False      # True = a run's rows replace the table wholesale
    no_shrink_fraction: float = 0.0   # largest fraction of a table's groups a write may drop
    lock_wait_seconds: float = 0.0    # 0.0 = a second writer fails immediately
    max_path_component_length: int = 128  # longest real identifier is a 20-char LEI
    #: Manifests, F1 indexes and tables are flushed to stable storage (file, then its
    #: directory) before and after the rename, so a power loss cannot leave one empty.
    #: Artefacts derived from a stored submission are not: they can be rebuilt.
    durable_records: bool = True

    # Self-check behaviour.
    #: ``verify`` skips unreferenced files whose path under ``raw/`` has a
    #: component starting with "." (.DS_Store, AppleDouble ``._*``, .Trashes):
    #: OS metadata, never written by the corpus. Referenced files are unaffected.
    verify_ignore_hidden: bool = True

    # open-data-store batches (chantier 8, ``store-batches``).
    store_duration_bands: tuple[tuple[str, int, int], ...] = DEFAULT_DURATION_BANDS
    #: Tags cross-checking each filing's reporting currency. Frozen after a first publish.
    store_currency_anchor_tags: tuple[str, ...] = DEFAULT_CURRENCY_ANCHOR_TAGS
    store_report_forms: tuple[str, ...] = DEFAULT_REPORT_FORMS
    #: A filing with no EDGAR acceptance time gets known_at = its filing date at this
    #: wall-clock time in this zone (end of the filing day, so never before the real
    #: acceptance), capped at the run's own time.
    store_known_at_fallback_tz: str = "America/New_York"
    store_known_at_fallback_time: str = "23:59:59"
    #: The zone in which EDGAR dates a filing (Eastern time). The stale-archive rule compares
    #: filing dates with the archive's fetch day and the run day in this zone; the fallback
    #: knob above does not affect it.
    store_edgar_day_tz: str = "America/New_York"
    #: A filing absent from the archive whose ``filed`` date is more than this many days after
    #: the run day is implausible (a typo in the feed): it never triggers a refresh.
    store_stale_filed_max_days_ahead: int = 7
    #: Statement positions (chantier 9, ``statements``). Bulk files appear some weeks after their
    #: quarter: before ``statements_publish_grace_days`` a 404 is normal, after it the run fails.
    statements_publish_grace_days: int = 45
    #: False deletes the 5.7 GB of zips once extracted. ``refresh_statements`` then returns at
    #: once: new quarters never arrive and ``inferred`` values do not upgrade. Only a deliberate
    #: ``statements --write`` downloads the archives again.
    statements_keep_archives: bool = True
    #: F1 pruning (``xbrl``, chantier 11). The largest share of an issuer's F1 records, within
    #: the run's year scope, one run may prune without --allow-shrink: above it the issuer is
    #: refused (a truncated companyfacts must not delete history).
    f1_prune_max_fraction: float = 0.10
    #: True: an issuer whose statement positions are missing is not pruned (positions decide
    #: values, so missing ones degrade the selection and must not delete history).
    f1_prune_requires_statements: bool = True
    #: F1 takes each period's SIC as of the filing that dates it (sub.txt in the statements
    #: archive), else as of the issuer's latest earlier bulk filing (TASK-178). With neither (a
    #: filing older than the bulk files, no statements file): ``current`` uses today's code from
    #: the submissions JSON (the earlier behaviour, a look-ahead, counted ``sic:current_fallback``);
    #: ``unknown`` leaves the period's sector unknown (``sic`` None, sector flags None).
    f1_sic_fallback: str = "current"
    #: The zone ``accepted_at`` is written in. The instant itself is EDGAR's UTC value
    #: (submissions JSON ``acceptanceDateTime``); only its written form uses this zone.
    accepted_at_zone: str = "America/New_York"
    #: Old filings carry a date-only placeholder (T05:00:00Z = midnight Eastern). True: an
    #: ``accepted_at`` that is exactly 00:00:00 in ``accepted_at_zone`` means "no time" -> None.
    accepted_at_midnight_is_placeholder: bool = True
    #: Lean filing Markdown (``filings-markdown``). A document whose Markdown keeps fewer than
    #: this share of the source's visible words is refused, and its filing is not written
    #: (``filings_md.convert``; recorded in the sidecar's ``conversion.min_word_ratio``).
    #: Within (0, 1]; real 10-Ks measure 0.997-1.000.
    conversion_min_word_ratio: float = 0.98
    #: An HTML document larger than this many bytes is refused (``too_large``), never
    #: truncated. The batch's own default: the live path (``live.documents.MAX_HTML_BYTES``,
    #: ``filing_document``, the MCP) keeps 20 MB. 64 MB admits the 22-26 MB
    #: iXBRL 10-Ks of large issuers (measured at 0.6.1, one process per document: AEP and AIG
    #: 26 MB, 6-9 s and 420-450 MB peak RSS; a synthetic 27 MB of General Mills' blank-separator
    #: layout 6-7 s, 470 MB; AEP doubled, 52 MB, 22-23 s, 730 MB). Must be > 0.
    max_html_bytes: int = 64_000_000
    #: A document under ``conversion_min_word_ratio`` is refused only when more than this many
    #: words are missing: an absolute tolerance for short documents, where one dropped
    #: signature line moves the ratio (a real EX-31 measures 0.989). Must be an int >= 0.
    conversion_missing_words_tolerance: int = 20
    #: A document whose Markdown holds more than this many U+FFFD characters is refused: text
    #: (``.txt``, SGML part), whose word ratio is 1.0 by construction, and HTML, whose word
    #: ratio compares two texts that carry the same ones. Counted: the U+FFFD our decoding or
    #: the HTML parser introduced (bytes the charset rule could not decode; a NUL byte, ``&#0;``,
    #: an out-of-range or a lone surrogate numeric reference; a surrogate PAIR of references is
    #: combined first). Not counted since 0.6.1: a U+FFFD the HTML source writes itself
    #: (``&#65533;``, ``&#xFFFD;``, or a literal one when the HTML decodes strictly as UTF-8;
    #: Pulte's OCR'd signature line): it is marked before the conversion and restored after,
    #: so it is kept where visible and never hides one of ours
    #: (``filings_md.convert.mark_written_replacements``).
    #: 0 fails closed on the counted ones; measure the ``replacement_chars`` refusals on a pilot run
    #: over older years before the full run. Must be an int >= 0.
    conversion_max_replacement_chars: int = 0
    #: Exhibit types whose failure refuses the filing as a primary's does (``filings-markdown``),
    #: instead of leaving the exhibit out: an EX-13 is the annual report itself, incorporated
    #: by reference into many 10-Ks. Matched on the index row's type, case-insensitive, as a
    #: prefix followed by the end or anything but a digit: ``EX-13`` matches ``EX-13``,
    #: ``EX-13.1``, ``EX-13A``, ``ex-13 (a)``, not ``EX-130``. A tuple of strings ending with a
    #: letter or digit (``EX-`` is refused; stored trimmed, upper case, deduplicated in order);
    #: ``()`` leaves out any failing exhibit.
    exhibit_refuse_types: tuple[str, ...] = ("EX-13",)
    #: The largest share of a filing that its left-out exhibits may hold (``filings-markdown``):
    #: above it the filing is refused (``exhibit_loss``). Each left-out exhibit counts by its
    #: source words over all text documents' source words, or, when its words were never
    #: counted (``too_large``), by its bytes over all text documents' bytes; the two shares
    #: add up. Within [0, 1]; the counted share is recorded in the sidecar's
    #: ``conversion.exhibit_loss_share``, each exhibit's own in ``conversion.skipped``.
    max_exhibit_loss_share: float = 0.10
    #: Exhibit types that never count toward ``max_exhibit_loss_share``: such an exhibit that
    #: fails conversion is still left out (``kept: skipped``, in the run report and the trail,
    #: retried by ``--only-skipped-exhibits``) but cannot refuse its filing. Material contracts
    #: (EX-10) and instruments (EX-4) are often long next to a short 10-K wrapper (Pulte
    #: 0000822416-26-000007: one U+FFFD in an EX-10 holding 0.556 of the words; PPL
    #: 0000922224-21-000006: an EX-4 at 0.246). Matched like ``exhibit_refuse_types`` (``EX-10``
    #: matches ``EX-10``, ``EX-10.11``, ``EX-10A``, never ``EX-101.*``); ``exhibit_refuse_types``
    #: wins. Validated like it; ``()`` exempts none.
    exhibit_loss_exempt_types: tuple[str, ...] = ("EX-10", "EX-4")
    #: ``filings-markdown`` stops after this many consecutive network or unexpected errors
    #: (counted after the fetcher's own retries; an issuer whose submissions JSON fails counts
    #: once; a 404 or an accession missing from that JSON does not count; a converted or refused
    #: filing resets the count): an EDGAR block (403) or a dead network must not burn through
    #: 17,000 filings. Must be an int >= 1.
    filings_md_max_consecutive_errors: int = 20
    #: ``filings-markdown`` fetches and converts this many filings at once (threads sharing one
    #: fetcher, so one SEC budget: ``requests_per_second`` holds across them; the main thread
    #: alone writes). ``1`` is the sequential run, byte for byte. An int within 1-16.
    filings_md_workers: int = 4

    # The open 10-K dataset (``open-10k``, docs/OPEN_10K.md).
    #: Hugging Face dataset, pinned to one commit: a revision is always a full commit hash.
    open_10k_dataset: str = "alea-institute/kl3m-data-edgar-10-k"
    open_10k_revision: str = "db0a4540aaf4b7409bb07f704d3e17d55bf4db90"
    #: The tokenizer its texts are stored with, pinned the same way and checked by its hash.
    open_10k_tokenizer: str = "alea-institute/kl3m-004-128k-cased"
    open_10k_tokenizer_revision: str = "363c3cef8c9f09bceb3d090c96ed1f40bcd78b55"
    open_10k_tokenizer_sha256: str = (
        "9df7c7431fafda4697b5a27ef833e706b01b92c2876ba89b763272f4299d95c6")
    #: Annual report forms imported, as the dataset writes them; each with its amendments (/A).
    open_10k_forms: tuple[str, ...] = DEFAULT_OPEN_10K_FORMS
    #: Exhibit types imported with the main document (type prefixes, matched like
    #: ``exhibit_refuse_types``). EX-13 is the annual report to shareholders, where many
    #: filings of the 1990s and 2000s keep their management discussion. ``()``: none.
    open_10k_exhibit_types: tuple[str, ...] = ("EX-13",)
    #: An acceptance time outside these New York hours (EDGAR's opening hours) is a
    #: placeholder or an error: it counts as unknown.
    open_10k_acceptance_hours: tuple[str, str] = ("06:00", "22:00")
    #: EDGAR dates a filing accepted after this New York time at the next business day: an
    #: acceptance on a day before the filing date is real only after it, and at most
    #: ``open_10k_acceptance_max_days_before`` days before (a long week-end).
    open_10k_acceptance_cutoff: str = "17:30"
    open_10k_acceptance_max_days_before: int = 7
    #: A dated company list gives a filing the name of its last date before it, when that date is
    #: at most this many days old (a quarterly list: a quarter, and some margin).
    open_10k_name_max_age_days: int = 100
    #: ``open-10k import`` stops after this many data files in a row could not be read.
    open_10k_max_consecutive_errors: int = 3
    #: ``open-10k compare``: the gate asks that the median share of our words found in the
    #: dataset's text reaches this.
    open_10k_compare_min_recall: float = 0.98
    #: ... and that at least this share of the filings reaches it: a median says nothing of the
    #: lower half.
    open_10k_compare_min_share: float = 0.9
    #: A text the dataset holds normalised is searched back from at most this many guesses, each
    #: proven by the published hash (``open10k.restore``). 0: no search.
    open_10k_restore_max_tries: int = 40

    edgar_country_codes: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_EDGAR_COUNTRY_CODES))

    # The vault documents contract (chantier 4).
    #: Which artefact a manifest row offers the RAG (``local_path`` / ``mime_type``), in order
    #: of preference among ``"pdf"`` (rendered PDF) and ``"text"`` (cleaned text): the first
    #: one the record points at wins; none -> the row has no ``local_path``.
    vault_artifact_preference: tuple[str, ...] = DEFAULT_VAULT_ARTIFACT_PREFERENCE
    #: Families written to ``manifest/`` (the vault reads it). A record of another family is
    #: refused there; F (``derived/f1/``) can never be listed.
    vault_families: tuple[str, ...] = DEFAULT_VAULT_FAMILIES

    def __post_init__(self) -> None:
        if isinstance(self.data_dir, str):
            self.data_dir = Path(self.data_dir)
        # A finite rate within (0, SEC max]: 0, negative or NaN would switch the throttle off.
        rps = self.requests_per_second
        if not (math.isfinite(rps) and 0 < rps <= SEC_MAX_REQUESTS_PER_SECOND):
            raise ValueError(
                f"requests_per_second must be a finite number within "
                f"(0, {SEC_MAX_REQUESTS_PER_SECOND}] (the SEC limit), got {rps!r}"
            )
        self.store_report_forms = tuple(str(f).strip().upper() for f in self.store_report_forms)
        _check_duration_bands(self.store_duration_bands)
        tags = self.store_currency_anchor_tags
        if not (isinstance(tags, tuple) and tags
                and all(isinstance(t, str) and len(t.split(":", 1)) == 2
                        and all(t.split(":", 1)) for t in tags)):
            raise ValueError(
                "store_currency_anchor_tags must be a non-empty tuple of full tags 'ns:Tag'")
        if self.f1_sic_fallback not in ("current", "unknown"):
            raise ValueError(f"f1_sic_fallback must be 'current' or 'unknown', "
                             f"got {self.f1_sic_fallback!r}")
        if self.statements_publish_grace_days < 0:
            raise ValueError("statements_publish_grace_days must be >= 0")
        if self.store_stale_filed_max_days_ahead < 0:
            raise ValueError("store_stale_filed_max_days_ahead must be >= 0")
        self.vault_artifact_preference = tuple(self.vault_artifact_preference)
        pref = self.vault_artifact_preference
        if not pref or len(set(pref)) != len(pref) or not set(pref) <= set(VAULT_ARTIFACT_KINDS):
            raise ValueError(
                f"vault_artifact_preference must be a non-empty tuple of distinct values among "
                f"{VAULT_ARTIFACT_KINDS}, got {pref!r}")
        self.vault_families = tuple(self.vault_families)
        fams = self.vault_families
        if (not fams or len(set(fams)) != len(fams)
                or not set(fams) <= set(_VAULT_FAMILY_CHOICES)):
            raise ValueError(
                f"vault_families must be a non-empty tuple of distinct families among "
                f"{_VAULT_FAMILY_CHOICES} (F is never a vault document), got {fams!r}")
        if not 0.0 <= self.f1_prune_max_fraction <= 1.0:
            raise ValueError("f1_prune_max_fraction must be within [0, 1]")
        try:
            ZoneInfo(self.store_known_at_fallback_tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"store_known_at_fallback_tz: unknown time zone "
                f"{self.store_known_at_fallback_tz!r}") from exc
        try:
            ZoneInfo(self.store_edgar_day_tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"store_edgar_day_tz: unknown time zone {self.store_edgar_day_tz!r}") from exc
        try:
            ZoneInfo(self.accepted_at_zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"accepted_at_zone: unknown time zone {self.accepted_at_zone!r}") from exc
        if not 0.0 < self.conversion_min_word_ratio <= 1.0:
            raise ValueError(f"conversion_min_word_ratio must be within (0, 1], "
                             f"got {self.conversion_min_word_ratio!r}")
        if isinstance(self.max_html_bytes, bool) or not isinstance(self.max_html_bytes, int) \
                or self.max_html_bytes <= 0:
            raise ValueError(f"max_html_bytes must be a positive int, got {self.max_html_bytes!r}")
        for name in ("conversion_missing_words_tolerance", "conversion_max_replacement_chars"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be an int >= 0, got {value!r}")
        for name in ("exhibit_refuse_types", "exhibit_loss_exempt_types"):
            types = getattr(self, name)
            if not (isinstance(types, (tuple, list))
                    and all(isinstance(t, str) and t.strip() and t.strip()[-1].isalnum()
                            for t in types)):
                raise ValueError(f"{name} must be a tuple of non-empty strings ending with a "
                                 f"letter or digit (a type prefix: 'EX-13'), got {types!r}")
            setattr(self, name, tuple(dict.fromkeys(t.strip().upper() for t in types)))
        share = self.max_exhibit_loss_share
        if isinstance(share, bool) or not isinstance(share, (int, float)) \
                or not 0.0 <= share <= 1.0:
            raise ValueError(f"max_exhibit_loss_share must be a number within [0, 1], got "
                             f"{share!r}")
        if isinstance(self.filings_md_max_consecutive_errors, bool) \
                or not isinstance(self.filings_md_max_consecutive_errors, int) \
                or self.filings_md_max_consecutive_errors < 1:
            raise ValueError("filings_md_max_consecutive_errors must be an int >= 1, got "
                             f"{self.filings_md_max_consecutive_errors!r}")
        if isinstance(self.filings_md_workers, bool) \
                or not isinstance(self.filings_md_workers, int) \
                or not 1 <= self.filings_md_workers <= MAX_FILINGS_MD_WORKERS:
            raise ValueError("filings_md_workers must be an int within "
                             f"1-{MAX_FILINGS_MD_WORKERS}, got {self.filings_md_workers!r}")
        self._check_open_10k()
        try:
            time.fromisoformat(self.store_known_at_fallback_time)
        except ValueError as exc:
            raise ValueError("store_known_at_fallback_time must be HH:MM:SS") from exc

    def _check_open_10k(self) -> None:
        for name in ("open_10k_revision", "open_10k_tokenizer_revision"):
            if not re.fullmatch(r"[0-9a-f]{40}", str(getattr(self, name))):
                raise ValueError(f"{name} must be a full commit hash (40 hex characters), got "
                                 f"{getattr(self, name)!r}")
        if not re.fullmatch(r"[0-9a-f]{64}", str(self.open_10k_tokenizer_sha256)):
            raise ValueError("open_10k_tokenizer_sha256 must be a SHA-256 in hex")
        self.open_10k_forms = tuple(self.open_10k_forms)
        if not self.open_10k_forms or not set(self.open_10k_forms) <= set(DEFAULT_OPEN_10K_FORMS):
            raise ValueError(f"open_10k_forms must be among {DEFAULT_OPEN_10K_FORMS}, got "
                             f"{self.open_10k_forms!r}")
        types = tuple(str(t).strip().upper() for t in self.open_10k_exhibit_types)
        if not all(re.fullmatch(r"EX-\d[0-9A-Z.]*", t) for t in types):
            raise ValueError(f"open_10k_exhibit_types must be exhibit types ('EX-13'), got "
                             f"{self.open_10k_exhibit_types!r}")
        self.open_10k_exhibit_types = tuple(dict.fromkeys(types))
        try:
            first, last = (time.fromisoformat(h) for h in self.open_10k_acceptance_hours)
        except (TypeError, ValueError) as exc:
            raise ValueError("open_10k_acceptance_hours must be two HH:MM times") from exc
        if first >= last:
            raise ValueError("open_10k_acceptance_hours must be in order")
        try:
            time.fromisoformat(self.open_10k_acceptance_cutoff)
        except (TypeError, ValueError) as exc:
            raise ValueError("open_10k_acceptance_cutoff must be a HH:MM time") from exc
        for name in ("open_10k_name_max_age_days", "open_10k_acceptance_max_days_before"):
            days = getattr(self, name)
            if isinstance(days, bool) or not isinstance(days, int) or days < 0:
                raise ValueError(f"{name} must be an int >= 0, got {days!r}")
        for name in ("open_10k_compare_min_recall", "open_10k_compare_min_share"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
                raise ValueError(f"{name} must be a number within [0, 1], got {value!r}")
        tries = self.open_10k_restore_max_tries
        if isinstance(tries, bool) or not isinstance(tries, int) or tries < 0:
            raise ValueError(f"open_10k_restore_max_tries must be an int >= 0, got {tries!r}")
        n = self.open_10k_max_consecutive_errors
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ValueError(f"open_10k_max_consecutive_errors must be an int >= 1, got {n!r}")

    @property
    def open_10k_dir(self) -> Path:
        """Working files of the pinned dataset: file list, tokenizer, index, downloads."""
        return self.data_dir / "open_10k" / self.open_10k_revision[:12]

    @property
    def user_agent(self) -> str:
        """SEC-compliant User-Agent string.

        Carries a contact address when one is configured; with no contact set
        it falls back to the bare tool name so we never broadcast a default
        email address.
        """
        if self.contact:
            return f"company-corpus/0.1 ({self.contact})"
        return "company-corpus/0.1"

    @property
    def min_delay_seconds(self) -> float:
        """Minimum spacing between requests to the same host."""
        return 1.0 / self.requests_per_second if self.requests_per_second else 0.0

    # ---- derived paths (mirror cb_corpus layout) ----
    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def manifest_dir(self) -> Path:
        return self.data_dir / "manifest"

    @property
    def universe_dir(self) -> Path:
        return self.data_dir / "universe"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def financials_dir(self) -> Path:
        return self.data_dir / "financials"

    @property
    def financials_eu_dir(self) -> Path:
        return self.data_dir / "financials_eu"

    @property
    def financials_register_dir(self) -> Path:
        return self.data_dir / "financials_register"

    @property
    def ownership_dir(self) -> Path:
        return self.data_dir / "ownership"

    @property
    def reference_dir(self) -> Path:
        return self.data_dir / "reference"

    @property
    def cik_lookup_path(self) -> Path:
        return self.reference_dir / "cik-lookup-data.txt"

    @property
    def name_cache_path(self) -> Path:
        return self.reference_dir / "name_cik_cache.csv"

    @property
    def discovery_errors_path(self) -> Path:
        return self.data_dir / "discovery_errors.jsonl"

    @property
    def f1_index_dir(self) -> Path:
        """Per-issuer F1 records (``<cik>.jsonl``), out of ``manifest/`` (chantier 4, spec §5.2):
        F1 is not a vault document, and its files stay under ``raw/<cik>/F1/``."""
        return self.data_dir / "derived" / "f1"

    def f1_index_file(self, cik: str) -> Path:
        return self.f1_index_dir / f"{normalize_cik(cik)}.jsonl"

    @property
    def vocabulary_path(self) -> Path:
        """The corpus vocabulary of the vault contract, at the data root (spec §3.2)."""
        return self.data_dir / "vocabulary.json"

    @property
    def f1_prune_log_path(self) -> Path:
        """One JSON line per pruned F1 record (chantier 11): the tombstones downstream readers need."""
        return self.data_dir / "f1_pruned.jsonl"

    def manifest_file(self, cik: str) -> Path:
        """Per-issuer manifest path: ``data/manifest/<zero-padded-cik>.jsonl``."""
        return self.manifest_dir / f"{normalize_cik(cik)}.jsonl"


def normalize_cik(cik: str | int | float) -> str:
    """Return a CIK as a zero-padded 10-digit string (EDGAR canonical form).

    Tolerates inputs like ``320193``, ``"0000320193"``, or ``"CIK0000320193"``, and a CIK
    that went through a decimal column (``"320193.0"``). Any other decimal and anything
    longer than ten digits is refused: keeping its digits would name another issuer.

    An all-zero input is REFUSED rather than padded. EDGAR assigns no CIK 0, so
    ``"0"`` / ``"0000000000"`` is always a placeholder a feed put where an
    identifier belonged; padding it minted one plausible key that every
    degenerate row in a run then shared, so they overwrote each other's manifest
    and financials table (DI-I4 / DI-M4).
    """
    text = re.sub(r"\.0+\Z", "", str(cik).strip())
    digits = "".join(ch for ch in text if ch.isdigit())
    if not digits.strip("0") or "." in text or len(digits) > 10:
        raise ValueError(f"not a valid CIK: {cik!r}")
    return digits.zfill(10)


#: ISO-17442: a LEI is exactly 20 upper-case alphanumerics.
LEI_RE = re.compile(r"\A[A-Z0-9]{20}\Z")


def normalize_lei(lei: str) -> str:
    """Return a LEI upper-cased and trimmed; validate the ISO-17442 shape.

    The EU financials writer used to pass the caller's raw LEI straight through
    as a filename while the SEC writer normalised its CIK, so a lower-case LEI
    in a spec file split one issuer's periods across two files on a
    case-sensitive filesystem, and recorded a path that does not exist as
    spelled on a case-folding one (DI-I7).

    The SHAPE is checked, not the ISO 7064 mod-97-10 check digits: whether a
    well-formed LEI exists is GLEIF's authority, not this function's, and the
    canonical spelling is all a path component needs.
    """
    value = str(lei).strip().upper()
    if not LEI_RE.match(value):
        raise ValueError(f"not a valid LEI: {lei!r}")
    return value


def normalize_cusip(cusip: str) -> str:
    """Return a CUSIP upper-cased and trimmed; validate length (8 or 9) + charset.

    A full CUSIP is 9 alphanumeric characters (issuer 6 + issue 2 + check 1); the
    8-character form (no check digit) also occurs in feeds and is accepted.
    """
    value = str(cusip).strip().upper()
    if len(value) not in (8, 9) or not value.isalnum():
        raise ValueError(f"not a valid CUSIP: {cusip!r}")
    return value


#: ISIN country codes whose national number is a CUSIP: the United States, Canada, Puerto
#: Rico, and the offshore domiciles numbered by the same agency (Bahamas, Bermuda, Cayman
#: Islands, Curacao under its old code AN, Marshall Islands, Panama, British Virgin Islands).
#: Each was checked on a listed SEC registrant, down to the CUSIP check digit (the pairs are
#: in tests/test_config.py).
#: Any other code holds a local number that only looks like one (XS a common code, DE a WKN,
#: GB, IE and JE a SEDOL), and the shape cannot tell: Portugal's and Poland's start with a
#: letter as offshore CUSIPs do. Liberia is out: Royal Caribbean's ISIN is not on its CUSIP.
CUSIP_ISIN_COUNTRIES: frozenset[str] = frozenset(
    {"US", "CA", "PR", "AN", "BM", "BS", "KY", "MH", "PA", "VG"})


def cusip6(value: str) -> str:
    """Return the 6-character issuer prefix (CUSIP6) from a CUSIP or an ISIN that embeds one.

    Such an ISIN is a country code of :data:`CUSIP_ISIN_COUNTRIES` + the 9-char CUSIP +
    a check digit (12 chars total); its embedded CUSIP6 is characters 2..8. Any other
    ISIN gives ``""``. Anything else is treated as a CUSIP and truncated to its first 6
    characters.
    """
    s = str(value).strip().upper()
    if len(s) == 12 and s[:2].isalpha():
        return s[2:8] if s[:2] in CUSIP_ISIN_COUNTRIES else ""
    return s[:6]


def cusip_full(value: str) -> str:
    """Return the full CUSIP (8-9 chars) from a CUSIP or an ISIN that embeds one, else ``""``.

    The embedded CUSIP is characters 2..11 (see :func:`cusip6` for which ISINs have one).
    A bare 8/9-char alphanumeric token is returned as-is.
    """
    s = str(value).strip().upper()
    if len(s) == 12 and s[:2].isalpha():
        return s[2:11] if s[:2] in CUSIP_ISIN_COUNTRIES else ""
    if len(s) in (8, 9) and s.isalnum():
        return s
    return ""


def _check_duration_bands(bands: tuple[tuple[str, int, int], ...]) -> None:
    """Bands are disjoint by construction (spec §4): refuse anything else."""
    spans = sorted((lo, hi, label) for label, lo, hi in bands)
    for lo, hi, label in spans:
        if not 0 < lo <= hi:
            raise ValueError(f"duration band {label}: need 0 < min <= max, got {lo}-{hi}")
    for (_, hi, a), (lo, _, b) in zip(spans, spans[1:]):
        if hi >= lo:
            raise ValueError(f"duration bands {a} and {b} overlap")
