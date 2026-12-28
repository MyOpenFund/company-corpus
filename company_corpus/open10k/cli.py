"""``company-corpus open-10k {index,import,compare}``. Imported by :mod:`company_corpus.cli`.

Exit codes follow the corpus's doctrine. Written filings are the ``sec`` row's documents (the
SEC is their authority, wherever the text was read). A refused filing is a local refusal: counted,
and not enough to degrade a run that wrote others. A data file that could not be read makes the
run partial: exit 3. ``compare`` exits 1 when its gate is closed.
"""
from __future__ import annotations

import argparse
import re
import statistics
from pathlib import Path

from ..config import Config
from ..storage import Storage
from .compare import compare_corpora, write_report
from .hub import Hub
from .index import build_index
from .pipeline import ImportReport, import_filings, refused_before
from .plan import Plan, load_members, make_plan, members_of
from .sec_archive import SecArchive


def _numbers(value: str) -> list[int]:
    try:
        out = sorted({int(v) for v in value.split(",") if v.strip()})
    except ValueError:
        out = []
    if not out or out[0] < 0:
        raise argparse.ArgumentTypeError(f"not a list of data file numbers: {value!r}")
    return out


def _years(value: str) -> tuple[int, int]:
    """``2008`` or ``1999-2008``: a list or a reversed range would select other years than
    those written."""
    m = re.fullmatch(r"([12]\d{3})(?:-([12]\d{3}))?", value.strip())
    first, last = (int(m.group(1)), int(m.group(2) or m.group(1))) if m else (1, 0)
    if first > last:
        raise argparse.ArgumentTypeError(f"a year or a range such as 1999-2008, got {value!r}")
    return first, last


def add_parser(sub, *, non_negative) -> None:
    p = sub.add_parser("open-10k", help="annual reports from a free public dataset, vanished "
                                        "companies included (docs/OPEN_10K.md)")
    do = p.add_subparsers(dest="open10k_cmd", required=True)

    do.add_parser("index", help="read the dataset's identifier columns once (about 130 MB)")
    im = do.add_parser("import", help="write the filings of the given companies (dry run by default)")
    who = im.add_mutually_exclusive_group(required=True)
    who.add_argument("--ciks", help="comma-separated CIKs")
    who.add_argument("--members", type=Path,
                     help="CSV with a cik column, and optionally name and quarter (ISO date)")
    im.add_argument("--years", type=_years, default=None, help="filing-year filter, e.g. 1999-2008 or 2008")
    im.add_argument("--files", type=_numbers, default=None,
                    help="only the filings of these data files, e.g. 5,9")
    im.add_argument("--limit", type=non_negative, default=None, help="cap the filings written")
    im.add_argument("--overwrite", action="store_true",
                    help="write again the dataset texts already there (never an SEC text)")
    im.add_argument("--fill-existing", action="store_true", dest="fill_existing",
                    help="also give a text to rows of the corpus that have none (filings-markdown "
                         "then skips them)")
    im.add_argument("--keep-files", action="store_true", dest="keep_files",
                    help="keep the data files downloaded (31 GB for all)")
    im.add_argument("--submissions-from", type=Path, default=None, dest="submissions_from",
                    help="corpus directory holding the SEC submissions archives (hour of filing, "
                         "names); default: --data-dir")
    im.add_argument("--write", action="store_true", help="download and write (else a plan only)")

    cm = do.add_parser("compare", help="the dataset's texts of --data-dir against our own")
    cm.add_argument("--against", type=Path, required=True, help="directory of the corpus holding our texts")
    cm.add_argument("--ciks", default=None, help="comma-separated CIKs (default: all)")
    cm.add_argument("--out", type=Path, default=None,
                    help="where compare.csv and compare.json go (default: the working folder)")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    from ..cli import _config

    config = _config(args)
    return {"index": _index, "import": _import, "compare": _compare}[args.open10k_cmd](args, config)


def _index(args: argparse.Namespace, config: Config) -> int:
    n = build_index(Hub(config), config)
    print(f"open-10k index — {n} data file(s) indexed, in {config.open_10k_dir}")
    return 0


def _import(args: argparse.Namespace, config: Config) -> int:
    from ..cli import _feed_local_refusals, _feed_report, _run_id

    hub, storage = Hub(config), Storage(config)
    members = load_members(args.members) if args.members else members_of(
        c for c in args.ciks.split(",") if c.strip())
    build_index(hub, config)
    plan = make_plan(config, storage, members, data_files=hub.files(), files=args.files, overwrite=args.overwrite,
                     fill_existing=args.fill_existing,
                     years=args.years or (None, None))
    if members.unnumbered:
        print(f"open-10k import — {len(members.unnumbered)} company name(s) of the list have no "
              f"SEC number and are left out: {'; '.join(members.unnumbered[:10])}")
    before = [f"{p.cik}/{p.accession}" for p in refused_before(plan, config)]
    _print_plan(plan, hub, before)
    report = getattr(args, "report", None)
    details = {"dataset": config.open_10k_dataset, "revision": config.open_10k_revision,
               "plan": {**dict(sorted(plan.counts.items())), "to_import": len(plan.filings),
                        "refused": len(plan.refused), "refused_before": before, "files": len(plan.files()),
                        "companies_absent": plan.companies_absent,
                        "companies_without_number": members.unnumbered,
                        "holes": len(plan.holes),
                        "date_conflict_items": plan.date_conflicts}}
    if not args.write:
        print("  dry run: no text downloaded, nothing written to the corpus")
        if report is not None:
            report.details = {"open_10k": details}
        _feed_report(report, "sec", seen=plan.counts["found"], new=len(plan.filings))
        return 0
    archive = SecArchive(Config(data_dir=args.submissions_from) if args.submissions_from else config,
                         accessions={p.accession for p in plan.filings})
    rep = import_filings(plan, config=config, hub=hub, storage=storage, members=members,
                         archive=archive, limit=args.limit, keep_files=args.keep_files,
                         run_id=_run_id(args))
    _print_import(rep, archive)
    if report is not None:
        report.details = {"open_10k": {**details, "import": {
            "written": rep.written, "refused": dict(rep.refused),
            "refused_before": rep.refused_before, "left": rep.left,
            "lost_with_file": rep.lost_with_file, "files_read": rep.files_read,
            "bytes_downloaded": rep.bytes_downloaded, "markdown_bytes": rep.markdown_bytes,
            "restored": rep.restored, "normalised": rep.normalised, "no_items": rep.no_items,
            "hours_known": rep.hours_known, "without_name": rep.without_name,
            "archives_corrupt": archive.corrupt,
            "aborted": rep.aborted, "wall_seconds": round(rep.wall_seconds, 1)}}}
    _feed_report(report, "sec", seen=plan.counts["found"], new=rep.written)
    _feed_local_refusals(report, rep.refused_items)  # not those a former run already recorded
    _feed_local_refusals(report, rep.file_errors)
    if rep.file_errors and report is not None:
        # The dataset's host is no authority of the registry: the partial run is said here.
        report.source("sec").truncated = True
    if rep.aborted:
        raise RuntimeError(f"open-10k import stopped: {rep.aborted}")
    return 0


def _print_plan(plan: Plan, hub: Hub, refused_before: list[str]) -> None:
    c = plan.counts
    print(f"open-10k import — found={c['found']} to-import={len(plan.filings)} held={c['held']} "
          f"held-without-text={c['held_without_text']} up-to-date={c['up_to_date']} "
          f"refused={len(plan.refused)} date-conflicts={c['date_conflicts']}")
    print(f"  data files to read: {len(plan.files())} "
          f"({plan.download_bytes(hub.files()) / 1e9:.2f} GB, one at a time)")
    if c["without_cik"]:
        print(f"  filings of the dataset naming no company, never imported: {c['without_cik']}")
    if plan.companies_absent:
        print(f"  companies without any filing: {len(plan.companies_absent)}: "
              + " ".join(plan.companies_absent[:20]))
    print(f"  company-years without an annual report in the dataset: {len(plan.holes)}"
          + (": " + " ".join(f"{k}/{y}" for k, y in plan.holes[:20]) if plan.holes else "")
          + (f"; refused by earlier runs, still missing: {len(refused_before)}: "
             + " ".join(refused_before[:20]) if refused_before else ""))
    for p, reason in plan.refused[:20]:
        print(f"  refused: {p.cik} {p.accession} {reason}")


def _print_import(rep: ImportReport, archive: SecArchive) -> None:
    print(f"open-10k import [WROTE] — written={rep.written} refused={rep.refused_total} "
          f"lost-with-file={rep.lost_with_file} left={rep.left} restored={rep.restored} normalised={rep.normalised} "
          f"no-items={rep.no_items} hours-known={rep.hours_known} "
          f"without-name={rep.without_name} files={rep.files_read} "
          f"downloaded={rep.bytes_downloaded}B markdown={rep.markdown_bytes}B "
          f"wall={rep.wall_seconds:.1f}s")
    if rep.refused:
        print("  refused: " + " ".join(f"{k}={v}" for k, v in sorted(rep.refused.items()))
              + " (see discovery_errors.jsonl)")
    if archive.corrupt:
        print(f"  damaged submissions archives, not used: {' '.join(archive.corrupt)}")


def _compare(args: argparse.Namespace, config: Config) -> int:
    ciks = [c for c in args.ciks.split(",") if c.strip()] if args.ciks else None
    rep = compare_corpora(ours=Config(data_dir=args.against), dataset=config, ciks=ciks)
    csv_path, json_path = write_report(rep, args.out or config.open_10k_dir / "compare")
    found = [r.ours_found for r in rep.rows if r.ours_found is not None]
    print(f"open-10k compare — compared={len(rep.rows)} only-ours={rep.only_ours} "
          f"only-dataset={rep.only_dataset} unreadable={len(rep.unreadable)} "
          f"median-ours-found={statistics.median(found) if found else float('nan'):.4f} "
          f"share-reaching-{config.open_10k_compare_min_recall}="
          f"{rep.share_reaching if rep.share_reaching is not None else float('nan'):.4f}")
    print(f"  {csv_path}\n  {json_path}")
    print("  gate: open" if rep.gate else f"  gate: closed ({'; '.join(rep.reasons)})")
    return 0 if rep.gate else 1
