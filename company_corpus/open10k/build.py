"""One filing of the dataset -> its Markdown, its sections sidecar and its manifest row, in the
form ``filings-markdown`` gives them, without stating what the dataset does not know."""
from __future__ import annotations

from .. import __version__
from ..config import Config
from ..filings_md.assemble import assemble_filing, filing_title
from ..filings_md.convert import Converted
from ..filings_md.index import SourceDoc
from ..models import EDGAR_ARCHIVES, KL3M_CREDIT, KL3M_LICENSE, FilingRecord
from ..taxonomy import FormType
from .plan import Members, PlannedFiling, dataset_id
from .sec_archive import SecArchive
from .restore import Text
from .tokens import fraction_slashes

PROVENANCE = "kl3m_edgar_10k"
#: Said of a text whose hash is not the published one. The dataset's card gives the cause; from the
#: stored tokens alone it cannot be proven.
NORMALIZATION = "NFKC (per the dataset's card, not verified)"
#: Forms cut with the 10-K's Items. The 10-KSB numbers its Items otherwise (Item 6 is the
#: management discussion, Item 7 the accounts): under these rules they would be mislabelled.
_TEN_K_ITEMS = ("10-K", "10-K405", "10-KT", "10KT405")


def _sections_form(form: str) -> str:
    base = form.removesuffix("/A")
    return "10-K" if base in _TEN_K_ITEMS else base


def record_for(planned: PlannedFiling, *, config: Config, members: Members, archive: SecArchive) -> FilingRecord:
    """The filing's row before its text: the stored one when another producer wrote it (its
    metadata win), else a new one. The name is the one of the filing day, or empty."""
    prior = planned.prior
    if prior is not None and prior.provenance != PROVENANCE:
        return prior
    cik, day = planned.cik, planned.filing_date
    if prior is not None and prior.filing_date != day:
        prior = None  # its names were those of another day
    company = archive.name(cik, day) or members.name_as_of(
        cik, day, max_age_days=config.open_10k_name_max_age_days) or (
            prior.company if prior is not None else "")  # a name known before stays
    folder = f"{EDGAR_ARCHIVES}/{int(cik)}/{planned.accession.replace('-', '')}"
    main = planned.wanted[0]
    return FilingRecord(
        cik=cik, form_type=FormType.A1, sec_form=planned.form, accession=planned.accession,
        title=f"{company or f'CIK {cik}'} {planned.form}", company=company,
        company_current=archive.current_name(cik) or members.latest_name(cik) or (
            prior.company_current if prior is not None else ""),
        filing_date=day, provenance=PROVENANCE,
        primary_doc_url=f"{folder}/{main.filename}" if main.filename else "",
        submission_url=f"{folder}/{planned.accession}.txt")


def build_filing(planned: PlannedFiling, texts: dict[int, Text], *, config: Config,
                 members: Members, archive: SecArchive) -> tuple[FilingRecord, str, dict]:
    """``texts``: per sequence, the text and what is proven of it.
    Returns the record (``accepted_at`` and ``sources`` set), the Markdown and the sidecar."""
    rec = record_for(planned, config=config, members=members, archive=archive)
    # The hour known from the archive, else the one a former import wrote in the row: the merge
    # of the manifest would keep it there, and the sidecar must say the same.
    accepted = archive.accepted_at(planned.cik, planned.accession, rec.filing_date or planned.filing_date)
    rec.accepted_at = rec.accepted_at or accepted or (
        planned.prior.accepted_at if planned.prior is not None else None)
    source = dataset_id(config)
    kept = {d.sequence for d in planned.wanted}

    docs = []
    for d in planned.wanted:
        text = texts[d.sequence].text.replace("\r\n", "\n").replace("\r", "\n")
        docs.append((SourceDoc(d.name, d.type, "", "", d.sequence), Converted(text, 0, 0, 1.0), b""))
    title = filing_title(rec.company or f"CIK {rec.cik}", planned.form, rec.period_of_report,
                         rec.filing_date or planned.filing_date)
    markdown, sidecar = assemble_filing(docs, form=_sections_form(planned.form), title=title,
                                        min_word_ratio=config.conversion_min_word_ratio)

    # What assemble_filing states of a conversion we did not make: replaced.
    folder = rec.submission_url.rsplit("/", 1)[0] if rec.submission_url else ""
    rec.sources = [
        {"seq": d.sequence, "type": d.type, "name": d.name,
         "url": f"{folder}/{d.filename}" if d.filename and folder else "",
         "sha256": None, "bytes": None, "kept": "markdown" if d.sequence in kept else "skipped",
         "reason": None, "dataset": source, "text_sha256": d.text_sha256,
         "text_exact": texts[d.sequence].exact if d.sequence in kept else None,
         "text_restored": texts[d.sequence].restored if d.sequence in kept else None}
        for d in planned.documents]
    by_seq = {s["seq"]: s for s in rec.sources}
    sidecar["form"] = planned.form
    sidecar["sources"] = [
        {"name": d.name, "type": d.type, "description": "", "url": by_seq[d.sequence]["url"],
         "sha256": None, "bytes": None, "dataset": source, "text_sha256": d.text_sha256,
         "text_exact": texts[d.sequence].exact, "text_restored": texts[d.sequence].restored}
        for d in planned.wanted]
    exact = all(texts[d.sequence].exact for d in planned.wanted)
    sidecar["conversion"] = {
        "package_version": __version__, "dataset": config.open_10k_dataset,
        "revision": config.open_10k_revision, "tokenizer": config.open_10k_tokenizer,
        "license": KL3M_LICENSE, "credit": KL3M_CREDIT, "text_exact": exact,
        "text_restored": any(texts[d.sequence].restored for d in planned.wanted),
        "normalization": None if exact else NORMALIZATION,
        "fraction_slashes": sum(fraction_slashes(texts[d.sequence].text) for d in planned.wanted
                                if not texts[d.sequence].exact)}
    sidecar["ciks"] = list(planned.ciks)
    sidecar["accepted_at"] = rec.accepted_at
    return rec, markdown, sidecar
