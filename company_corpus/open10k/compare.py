"""``open-10k compare``: the dataset's texts against ours, on filings held in both corpora.

It reads both corpora and changes no filing. It answers one question before the two are mixed: does the dataset's text of a filing
hold the words ours holds, in the same Items, under the same date? Only the main document is
compared: our Markdown carries every text exhibit, the dataset's only some.
"""
from __future__ import annotations

import csv
import io
import json
import re
import statistics
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..config import Config
from ..filings_md.convert import _ESCAPE, _IMAGE, _LINK, _LIST_MARKER, _TAG
from ..models import FilingRecord
from ..storage import ManifestUnreadable, Storage, _atomic_write_text

#: A word: letters and digits, inner separators kept (``1,234.5``, ``company's``). Marks around
#: it do not count: the two converters place ``$``, ``%`` and brackets differently.
_WORD = re.compile(r"[^\W_]+(?:[.,'\u2019-][^\W_]+)*")
#: First filing year of each period of the summary.
PERIODS = (1993, 2001, 2009, 2019)


def words(markdown: str) -> Counter:
    text = _LINK.sub(r"\1", _IMAGE.sub("", markdown))
    text = _ESCAPE.sub(r"\1", _LIST_MARKER.sub("", _TAG.sub(" ", text)))
    return Counter(_WORD.findall(unicodedata.normalize("NFKC", text).lower()))


def _share(part: Counter, whole: Counter) -> float | None:
    """The share of ``whole``'s words found in ``part`` (repeats counted)."""
    total = whole.total()
    return (part & whole).total() / total if total else None


@dataclass
class Compared:
    cik: str
    accession: str
    form: str
    ours_date: str | None
    dataset_date: str | None
    text_exact: bool | None
    ours_words: int
    dataset_words: int
    ours_found: float | None  # share of our words found in the dataset's text
    dataset_found: float | None  # share of the dataset's words found in ours
    items_both: int
    items_only_ours: str
    items_only_dataset: str
    lowest_item: str  # the common Item with the lowest share of our words found
    lowest_item_found: float | None


@dataclass
class CompareReport:
    rows: list[Compared] = field(default_factory=list)
    only_ours: int = 0
    only_dataset: int = 0
    unreadable: list[str] = field(default_factory=list)
    gate: bool = False
    share_reaching: float | None = None  # filings with enough of our words found, over all
    reasons: list[str] = field(default_factory=list)
    periods: list[dict] = field(default_factory=list)


class _Unreadable(ValueError):
    pass


def _main_part(config: Config, rec: FilingRecord) -> tuple[str, dict[str, str], dict]:
    """The main document's Markdown, its Items by name, and the sidecar."""
    try:
        md = (config.data_dir / rec.markdown_path).read_bytes().decode("utf-8")
        sidecar = json.loads((config.data_dir / (rec.sections_path or "")).read_text("utf-8"))
        main = sidecar["sources"][0]["name"]
        own = [s for s in sidecar["sections"] if s["source"] == main and s["kind"] != "exhibit"]
        text = "".join(md[s["start"]:s["end"]] for s in own)
        return text, {s["name"]: md[s["start"]:s["end"]] for s in own if s["kind"] == "item"}, sidecar
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise _Unreadable(f"{rec.cik} {rec.accession}: {type(exc).__name__}: {exc}") from exc


def compare_filing(ours: FilingRecord, theirs: FilingRecord, *, ours_config: Config,
                   dataset_config: Config) -> Compared:
    a, a_items, _ = _main_part(ours_config, ours)
    b, b_items, sidecar = _main_part(dataset_config, theirs)
    wa, wb = words(a), words(b)
    common = {n: _share(words(b_items[n]), words(a_items[n])) for n in a_items if n in b_items}
    scored = {n: s for n, s in common.items() if s is not None}
    lowest = min(scored, key=scored.__getitem__, default="")
    return Compared(
        cik=ours.cik, accession=ours.accession, form=theirs.sec_form,
        ours_date=ours.filing_date.isoformat() if ours.filing_date else None,
        dataset_date=theirs.filing_date.isoformat() if theirs.filing_date else None,
        text_exact=(sidecar.get("conversion") or {}).get("text_exact"),
        ours_words=wa.total(), dataset_words=wb.total(),
        ours_found=_share(wb, wa), dataset_found=_share(wa, wb), items_both=len(common),
        items_only_ours=" ".join(n for n in a_items if n not in b_items),
        items_only_dataset=" ".join(n for n in b_items if n not in a_items),
        lowest_item=lowest, lowest_item_found=scored.get(lowest))


def compare_corpora(*, ours: Config, dataset: Config, ciks: Iterable[str] | None = None
                    ) -> CompareReport:
    """Every filing whose text is the SEC's in ``ours`` and the dataset's in ``dataset``.

    The gate opens when at least one filing was compared, every one could be read, no filing
    date differs, the median of ``ours_found`` reaches ``open_10k_compare_min_recall``, and so do
    at least ``open_10k_compare_min_share`` of the filings. The thresholds are ``dataset``'s."""
    mine, other, report = Storage(ours), Storage(dataset), CompareReport()
    for cik in (ciks if ciks is not None
                else sorted(p.stem for p in dataset.manifest_dir.glob("*.jsonl"))):
        try:  # strictly: a damaged line read as "no such filing" would hide it from the gate
            a, b = ({r.accession: r for r in s.load_manifest(
                cik, strict=s.config.manifest_file(cik).exists()).values()} for s in (mine, other))
        except ManifestUnreadable as exc:
            report.unreadable.append(str(exc))
            continue
        a = {k: r for k, r in a.items() if r.markdown_source == "sec"}
        b = {k: r for k, r in b.items() if r.markdown_source not in (None, "sec")}
        report.only_ours += len(a.keys() - b.keys())
        report.only_dataset += len(b.keys() - a.keys())
        for accession in sorted(a.keys() & b.keys()):
            try:
                report.rows.append(compare_filing(a[accession], b[accession], ours_config=ours,
                                                  dataset_config=dataset))
            except _Unreadable as exc:
                report.unreadable.append(str(exc))
    _judge(report, dataset.open_10k_compare_min_recall, dataset.open_10k_compare_min_share)
    return report


def _reaching(rows: list[Compared], min_recall: float) -> int:
    return sum(r.ours_found is not None and r.ours_found >= min_recall for r in rows)


def _judge(report: CompareReport, min_recall: float, min_share: float) -> None:
    rows = report.rows
    if not rows:
        report.reasons.append("no filing held in both")
    if report.unreadable:
        report.reasons.append(f"{len(report.unreadable)} filing(s) or manifest(s) could not be read")
    blank = sum(not r.ours_words or not r.dataset_words for r in rows)
    if blank:
        report.reasons.append(f"{blank} filing(s) have no word in a main document")
    differ = sum(r.ours_date != r.dataset_date for r in rows)
    if differ:
        report.reasons.append(f"{differ} filing date(s) differ")
    found = [r.ours_found for r in rows if r.ours_found is not None]
    if rows and (not found or statistics.median(found) < min_recall):
        median = f"{statistics.median(found):.3f}" if found else "unknown"
        report.reasons.append(f"median share of our words found {median} < {min_recall}")
    if rows:
        reaching = _reaching(rows, min_recall)
        report.share_reaching = reaching / len(rows)
        if report.share_reaching < min_share:
            report.reasons.append(f"only {reaching} of {len(rows)} filings have {min_recall} of our "
                                  f"words found (at least {min_share:.0%} asked)")
    report.gate = not report.reasons
    for n, first in enumerate(PERIODS):
        last = PERIODS[n + 1] - 1 if n + 1 < len(PERIODS) else 9999
        own = [r for r in rows if r.dataset_date and first <= int(r.dataset_date[:4]) <= last]
        shares = sorted(r.ours_found for r in own if r.ours_found is not None)
        if own:
            report.periods.append({
                "from": first, "to": None if last == 9999 else last, "filings": len(own),
                "median_ours_found": statistics.median(shares) if shares else None,
                "tenth_lowest_ours_found": shares[len(shares) // 10] if shares else None,
                "share_reaching": _reaching(own, min_recall) / len(own),
                "same_items": sum(not r.items_only_ours and not r.items_only_dataset for r in own),
                "dates_differ": sum(r.ours_date != r.dataset_date for r in own)})


def write_report(report: CompareReport, out: Path) -> tuple[Path, Path]:
    """``compare.csv`` (one line per filing) and ``compare.json`` (the summary) in ``out``."""
    names = list(Compared.__dataclass_fields__)
    text = io.StringIO()
    writer = csv.DictWriter(text, names, lineterminator="\n")
    writer.writeheader()
    writer.writerows(asdict(r) for r in report.rows)
    _atomic_write_text(out / "compare.csv", text.getvalue())
    summary = {"gate": report.gate, "reasons": report.reasons, "compared": len(report.rows),
               "only_ours": report.only_ours, "only_dataset": report.only_dataset,
               "unreadable": report.unreadable, "share_reaching": report.share_reaching,
               "periods": report.periods}
    _atomic_write_text(out / "compare.json", json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    return out / "compare.csv", out / "compare.json"
