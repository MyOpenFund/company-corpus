"""Semiannual summaries of the local corpus per issuer, and a comparison of two scans (spec 13 §7).

Usage::

    python scripts/semiannual_scan.py --data-dir ~/company-corpus-data [--ciks 1652044 ...]
        [--jobs 4] --out scan.json
    python scripts/semiannual_scan.py --compare before.json [before2.json ...] after.json

Offline: reads ``<data-dir>/raw/<cik>/F1/companyfacts.json`` only (no statements, no network).
Per issuer it writes:

- ``by_frequency``: the summaries (``build_summaries`` + ``attach_ttm``) per frequency label;
- ``semiannual_in_quarterly_years``: semiannual summaries in a fiscal year holding a filed quarter
  (expected rare: R1's gap cases, e.g. a year missing its Q1);
- ``overlap_years``: fiscal years with no filed quarter that hold a semiannual summary, a 9-month
  year-to-date row and **a quarterly summary** (spec R2: an old semiannual year with a 9M whose
  H2 overlaps Q3 + Q4). The quarterly summary is required: a semiannual reporter that never files
  a quarter has derived Q3/Q4 rows but no quarterly summaries, so its years are not counted;
- ``ttm_marked``: summaries with a TTM mark (``ttm_from_derived``, read with ``getattr`` so the
  script also runs on code before chantier 13);
- ``semiannual_then_quarterly`` / ``old_semiannual_years``: fiscal years with a filed 6M and no
  filed quarter, ending before the issuer's first filed quarter;
- ``week_52_53``: the issuer has 52/53-week fiscal years (363 or 370 days from start to end);
- ``view`` (only where ``concepts.view`` exists): concept rows, those with ``period_published``,
  metric rows, marked metric rows;
- ``summaries``: every summary's period end, frequency, publication date, accession, values,
  derived metrics and TTM, which ``--compare`` diffs;
- ``ambiguous_records``, ``candidates_per_record`` (histogram: candidate count -> records),
  ``metric_gap_rows`` (metric key -> gap rows ``ambiguous input``) and ``agreed_within_rounding``
  (spec 14 §5.6; only where ``ambiguous_quarters`` exists, the gap rows only with the view).

The scan exits 1 when an issuer fails (its entry holds ``error``) or when a ``--ciks`` entry has
no companyfacts (listed in ``missing``), so a shrunken scan never passes for a full one.

``--compare A [A2 ...] B`` prints the summaries B adds per frequency and per issuer, and every
summary B removes or re-dates, or whose value changed. It exits 1 when there is any of those, or
when B adds a summary that is not semiannual, or when an issuer fails in B only. With several runs
of the base code (A, A2, ...), the fields on which those runs disagree are listed as unstable and
never fail. Before spec 13 D4, ``with_derived_quarters`` kept whichever of several competing
derivations the row order met first, so a few issuers (Deckers, Kyndryl, Viatris) varied from run
to run; D4 fixed that, so runs of code that includes it should show no unstable field.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path

import company_corpus
from company_corpus.concepts.summaries import (attach_ttm, build_summaries, derived_formula,
                                               select_for_f1, with_quarters)
from company_corpus.concepts.quarters import hidden_semiannual

try:  # chantier 14 only
    from company_corpus.concepts.quarters import ambiguous_quarters, with_derived_quarters
except ImportError:  # pragma: no cover - code before chantier 14
    ambiguous_quarters = with_derived_quarters = None

try:  # chantier 13 only
    from company_corpus.concepts.view import fundamentals_rows
except ImportError:  # pragma: no cover - code before chantier 13
    fundamentals_rows = None

_SEMI = "semi-annual"


def _plain(obj):
    """JSON-safe copy (dates as ISO strings)."""
    return json.loads(json.dumps(obj, default=str))


def _fiscal_years(rows: list[dict]) -> list[tuple[date, date]]:
    """The issuer's fiscal-year spans: its filed annual rows of 350–380 days, a span overlapping
    another left out (trailing-twelve-month spans)."""
    spans = {(r["period_start"], r["valid_date"]) for r in rows
             if r["frequency"] == "annual" and r.get("period_start") is not None
             and derived_formula(r) is None
             and 350 <= (r["valid_date"] - r["period_start"]).days <= 380}
    return sorted((a, b) for a, b in spans
                  if not any((c, d) != (a, b) and c <= b and a <= d for c, d in spans))


def _year_of(end: date, years: list[tuple[date, date]]) -> tuple[date, date] | None:
    """The fiscal year holding ``end``; past the known ones, the nearest shifted by whole years."""
    for lo, hi in years:
        if lo < end <= hi:
            return lo, hi
    if not years:
        return None
    lo, hi = years[-1] if end > years[-1][1] else years[0]
    step = 1 if end > hi else -1
    for _ in range(40):
        if lo < end <= hi:
            return lo, hi
        lo, hi = _shift(lo, step), _shift(hi, step)
    return None


def _shift(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February
        return day.replace(year=day.year + years, day=28)


def _summary_entry(s) -> dict:
    return {"period_end": s.period_end.isoformat() if s.period_end else None,
            "frequency": s.frequency,
            "publication_date": s.publication_date.isoformat() if s.publication_date else None,
            "accession": s.accession,
            "values": {k: v.get("value") for k, v in s.values.items()},
            "derived": {k: m.get("value") for k, m in s.derived.items()},
            "ttm": {k: m.get("value") for k, m in s.ttm.items()}}


def scan_issuer(path: str) -> dict:
    facts = json.loads(Path(path).read_text(encoding="utf-8"))
    name = facts.get("entityName") or ""
    out: dict = {"name": name}
    summaries = build_summaries(facts, company=name, company_current=name)
    attach_ttm(facts, summaries)
    sel_rows = select_for_f1(facts).rows
    rows = with_quarters(sel_rows)
    years = _fiscal_years(rows)
    filed_q = [r for r in rows if r["frequency"] == "quarterly" and derived_formula(r) is None]
    filed_6m = [r for r in rows if r["frequency"] == "semiannual" and derived_formula(r) is None]
    q_years = {_year_of(r["valid_date"], years) for r in filed_q} - {None}
    nine_years = {_year_of(r["valid_date"], years) for r in rows if r["frequency"] == "ytd9"}
    semi_years = {_year_of(r["valid_date"], years) for r in filed_6m} - {None} - q_years
    first_q = min((r["valid_date"] for r in filed_q), default=None)
    old_semi = sorted(y for y in semi_years if first_q is not None and y[1] < first_q)

    semi = [s for s in summaries if s.frequency == _SEMI]
    quarterly_years = {_year_of(s.period_end, years) for s in summaries
                       if s.frequency == "quarterly"}
    in_q_years = [s.period_end.isoformat() for s in semi
                  if _year_of(s.period_end, years) in q_years]
    overlap = sorted({y for s in semi if (y := _year_of(s.period_end, years)) is not None
                      and y in quarterly_years and y in nine_years and y not in q_years})
    out.update({
        "by_frequency": dict(Counter(s.frequency for s in summaries)),
        "semiannual_in_quarterly_years": len(in_q_years),
        "semiannual_in_quarterly_years_ends": in_q_years,
        "overlap_years": [hi.isoformat() for _, hi in overlap],
        "ttm_marked": sum(1 for s in summaries if getattr(s, "ttm_from_derived", None)),
        "semiannual_then_quarterly": bool(old_semi) and first_q is not None,
        "old_semiannual_years": [hi.isoformat() for _, hi in old_semi],
        "first_filed_quarter": first_q.isoformat() if first_q else None,
        "week_52_53": any((hi - lo).days in (363, 370) for lo, hi in years),
        "hidden_semiannual": len(hidden_semiannual(rows)),
        "summaries": _plain([_summary_entry(s) for s in summaries]),
    })
    if fundamentals_rows is not None:
        view = fundamentals_rows(sel_rows, summaries)
        concept = [r for r in view if r["kind"] == "concept"]
        metric = [r for r in view if r["kind"] == "metric"]
        out["view"] = {"concept_rows": len(concept),
                       "with_period_published": sum(1 for r in concept if r["period_published"]),
                       "metric_rows": len(metric),
                       "marked_metric_rows": sum(1 for r in metric if r["derived"]),
                       "marked_ttm_rows": sum(1 for r in metric if r["derived"] and r["ttm"])}
    if ambiguous_quarters is not None:
        out.update(_ambiguity_counts(sel_rows, view if fundamentals_rows is not None else None))
    return out


def _ambiguity_counts(sel_rows: list[dict], view: list[dict] | None) -> dict:
    """Spec 14 §5.6: the ambiguity records, their candidate counts, the metric gap rows by metric
    key (from the issuer's view, when it exists) and the quarters that agreed within rounding."""
    records = ambiguous_quarters(sel_rows)
    counters: Counter = Counter()
    with_derived_quarters(sel_rows, counters=counters)
    out = {"ambiguous_records": len(records),
           "candidates_per_record": dict(Counter(str(len(r["candidates"])) for r in records)),
           "agreed_within_rounding": counters["quarters:agreed_within_rounding"]}
    if view is not None:
        out["metric_gap_rows"] = dict(Counter(
            r["key"] for r in view if r["kind"] == "metric" and r["value"] is None
            and r["derived"] == "ambiguous input"))
    return out


def _safe_scan(item: tuple[str, str]) -> tuple[str, dict]:
    cik, path = item
    try:
        return cik, scan_issuer(path)
    except Exception as exc:  # one bad issuer must not stop the scan
        return cik, {"error": f"{type(exc).__name__}: {exc}"}


def scan(data_dir: Path, ciks: list[str] | None, jobs: int) -> dict:
    raw = data_dir / "raw"
    wanted = sorted(p.name for p in raw.iterdir() if p.is_dir()) if not ciks else \
        [c.zfill(10) for c in ciks]
    items = [(c, str(raw / c / "F1" / "companyfacts.json")) for c in wanted
             if (raw / c / "F1" / "companyfacts.json").is_file()]
    found = {c for c, _ in items}
    missing = [c for c in wanted if c not in found] if ciks else []
    if jobs > 1:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            issuers = dict(pool.map(_safe_scan, items, chunksize=4))
    else:
        issuers = dict(map(_safe_scan, items))
    return {"code": str(Path(company_corpus.__file__).resolve().parent),
            "version": getattr(company_corpus, "__version__", None), "issuers": issuers,
            "missing": missing}


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True)  # NaN-safe equality


_PARTS = ("values", "derived", "ttm")


def _indexed(summaries: list[dict]) -> dict[tuple, dict]:
    """The summaries by ``(period_end, frequency, n)``: several summaries of one period and
    frequency stay distinct, ``n`` ranking them by (accession, publication date)."""
    groups: dict[tuple, list[dict]] = {}
    for e in summaries:
        groups.setdefault((e["period_end"], e["frequency"]), []).append(e)
    return {(*g, n): e for g, es in groups.items()
            for n, e in enumerate(sorted(es, key=lambda e: (e["accession"] or "",
                                                            e["publication_date"] or "")))}


def _fields(issuer: dict) -> dict[tuple, str]:
    """Every compared field of one issuer's scan, canonical: ``(period_end, frequency, n, "date")``
    for the publication date and accession, ``(period_end, frequency, n, part, key)`` for a
    value."""
    out = {}
    for k, e in _indexed(issuer["summaries"]).items():
        out[(*k, "date")] = _canon([e["publication_date"], e["accession"]])
        for part in _PARTS:
            for x, v in e[part].items():
                out[(*k, part, x)] = _canon(v)
    return out


def unstable_fields(bases: list[dict]) -> dict[str, dict[tuple, list]]:
    """Per issuer, the fields on which runs of the same code disagree (present in some runs only,
    or with different values): pre-existing nondeterminism, each with its values per run. A run
    without the issuer (a ``--ciks`` rerun of a few issuers) is left out for it."""
    out: dict[str, dict[tuple, list]] = {}
    for cik in set().union(*(b["issuers"] for b in bases)):
        runs = [r for b in bases if (r := b["issuers"].get(cik)) is not None]
        if len(runs) < 2 or any("error" in r for r in runs):
            continue
        fields = [_fields(r) for r in runs]
        for f in set().union(*fields):
            seen = [x.get(f) for x in fields]
            if len(set(seen)) > 1:
                out.setdefault(cik, {})[f] = seen
    return out


def compare(a: dict, b: dict, *more_bases: dict) -> tuple[dict, list[str], list[str]]:
    """Summary of B against the base scan A, the failures (removed, re-dated, changed,
    unexpected) and the unstable fields. ``more_bases``: other runs of A's code. A field of B is
    reported only when its value (or absence) is outside the set of values the base runs hold
    for it: a field the base runs disagree on is unstable (pre-existing), listed apart, and B
    passes when it takes one of their values. Summaries of one period and frequency are told
    apart by their accession (see :func:`_indexed`). An issuer is compared against the base runs
    that hold it."""
    bases = [a, *more_bases]
    unstable = unstable_fields(bases) if more_bases else {}
    added_by_freq, added_by_issuer, failures = Counter(), Counter(), []
    for cik in sorted(set().union(*(x["issuers"] for x in bases)) | set(b["issuers"])):
        runs = [r for x in bases if (r := x["issuers"].get(cik)) is not None]
        good = [r for r in runs if "error" not in r]
        ib = b["issuers"].get(cik)
        if ib is None or "error" in ib:
            if good:
                failures.append(f"{cik}: fails in B only: {ib and ib.get('error')}")
            continue
        if not good:
            failures.append(f"{cik}: no A scan to compare "
                            f"({runs[0].get('error') if runs else None})")
            continue
        name = ib["name"]
        base_f, new_f = [_fields(r) for r in good], _fields(ib)

        def allowed(f):
            return {x.get(f) for x in base_f}

        periods = sorted({f[:3] for x in (*base_f, new_f) for f in x}, key=repr)
        for k in periods:
            date_f = (*k, "date")
            ok, got = allowed(date_f), new_f.get(date_f)
            if got in ok:
                pass
            elif got is None:
                failures.append(f"{cik} {name}: removed {k}")
                continue
            elif ok == {None}:
                added_by_freq[k[1]] += 1
                added_by_issuer[cik] += 1
                if k[1] != _SEMI:
                    failures.append(f"{cik} {name}: added a non-semiannual summary {k}")
                continue
            else:
                failures.append(f"{cik} {name}: re-dated {k}: "
                                f"{' | '.join(sorted(map(str, ok - {None})))} -> {got}")
                continue
            if got is None:
                continue  # absent from B and from some base run: unstable as a whole
            for part in _PARTS:
                names = {f[4] for x in (*base_f, new_f) for f in x if f[:3] == k and f[3] == part
                         and len(f) == 5}
                changed = sorted(x for x in names
                                 if new_f.get((*k, part, x)) not in allowed((*k, part, x)))
                if changed:
                    failures.append(f"{cik} {name}: changed {part} {k}: {changed}")
    names = {cik: next(r["name"] for x in bases if (r := x["issuers"].get(cik)))
             for cik in unstable}
    unstable_lines = [f"{cik} {names[cik]}: {' '.join(map(str, f))}: "
                      + " | ".join(str(v) for v in vals)
                      for cik in sorted(unstable) for f, vals in sorted(unstable[cik].items())]
    report = {"issuers_a": len(a["issuers"]), "issuers_b": len(b["issuers"]),
              "base_runs": 1 + len(more_bases),
              "errors_a": sum(1 for i in a["issuers"].values() if "error" in i),
              "errors_b": sum(1 for i in b["issuers"].values() if "error" in i),
              "added_by_frequency": dict(added_by_freq),
              "issuers_affected": len(added_by_issuer),
              "added_by_issuer": [(cik, b["issuers"][cik]["name"], n)
                                  for cik, n in added_by_issuer.most_common()],
              "unstable_issuers": sorted(unstable),
              "unstable_fields": len(unstable_lines)}
    return report, failures, unstable_lines


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--data-dir", type=Path)
    p.add_argument("--ciks", nargs="+")
    p.add_argument("--jobs", type=int, default=1)
    p.add_argument("--out", type=Path)
    p.add_argument("--compare", nargs="+", type=Path, metavar="SCAN",
                   help="BASE [BASE2 ...] NEW: NEW against the base scan; extra base runs mark "
                        "the fields they disagree on unstable (pre-existing), never a failure")
    args = p.parse_args(argv)
    if args.compare:
        if len(args.compare) < 2:
            p.error("--compare takes BASE [BASE2 ...] NEW")
        *bases, b = (json.loads(x.read_text(encoding="utf-8")) for x in args.compare)
        report, failures, unstable = compare(bases[0], b, *bases[1:])
        print(json.dumps(report, indent=1))
        print(f"unstable between base runs (pre-existing, not failures): {len(unstable)}")
        for u in unstable:
            print(f"  {u}")
        print(f"removed/re-dated/changed/unexpected: {len(failures)}")
        for f in failures:
            print(f"  {f}")
        return 1 if failures else 0
    if not (args.data_dir and args.out):
        p.error("--data-dir and --out are required without --compare")
    result = scan(args.data_dir.expanduser(), args.ciks, args.jobs)
    args.out.write_text(json.dumps(result, indent=None, sort_keys=True) + "\n", encoding="utf-8")
    errors = sum(1 for i in result["issuers"].values() if "error" in i)
    print(f"{len(result['issuers'])} issuers scanned ({errors} errors) with {result['code']}"
          f" -> {args.out}")
    for cik, issuer in sorted(result["issuers"].items()):
        if "error" in issuer:
            print(f"  error {cik}: {issuer['error']}")
    if result["missing"]:
        print(f"  no companyfacts for: {' '.join(result['missing'])}")
    return 1 if errors or result["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
