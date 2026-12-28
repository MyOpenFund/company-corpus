"""Which filings to import, from the local index alone: nothing is downloaded here."""
from __future__ import annotations

import csv
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import duckdb

from ..config import Config, normalize_cik
from ..filings_md.pipeline import _type_matches, _up_to_date
from ..models import FilingRecord
from ..storage import Storage
from ..taxonomy import FormType
from .hub import DataFile
from .index import IndexMismatch, index_file


@dataclass
class Members:
    """The companies asked for; ``names``: per company, ``(day, name)`` in date order, from a
    dated list; ``years``: the years each was in that list (empty without dates)."""

    ciks: list[str]
    names: dict[str, list[tuple[date, str]]] = field(default_factory=dict)
    years: dict[str, set[int]] = field(default_factory=dict)
    #: Names of the list's lines without a SEC number: companies that cannot be imported.
    unnumbered: list[str] = field(default_factory=list)

    def name_as_of(self, cik: str, day: date, *, max_age_days: int) -> str | None:
        """The list's name at its last date not after ``day``. None before its first date (a
        name nobody knew yet), and when that date is more than ``max_age_days`` old: the
        company left the list, and may have changed its name since."""
        names = self.names.get(cik, [])
        n = bisect_right([d for d, _ in names], day)
        if not n or (day - names[n - 1][0]).days > max_age_days:
            return None
        return names[n - 1][1]

    def latest_name(self, cik: str) -> str | None:
        names = self.names.get(cik)
        return names[-1][1] if names else None


def members_of(ciks: Iterable[str]) -> Members:
    return Members(list(dict.fromkeys(normalize_cik(c) for c in ciks)))


def load_members(path: Path) -> Members:
    """A CSV with a ``cik`` column, and optionally ``name`` and ``quarter`` (ISO date)."""
    out = Members([])
    with Path(path).open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if "cik" not in (reader.fieldnames or ()):
            raise ValueError(f"{path}: no cik column")
        for n, row in enumerate(reader, start=2):
            raw = (row["cik"] or "").strip()
            if not raw:
                name = (row.get("name") or "").strip() or f"line {n}"
                if name not in out.unnumbered:
                    out.unnumbered.append(name)
                continue
            if not re.fullmatch(r"[0-9]{1,10}", raw):
                raise ValueError(f"{path}, line {n}: not a SEC number: {raw!r}")
            cik = normalize_cik(raw)
            if cik not in out.years:
                out.ciks.append(cik)
                out.years[cik] = set()
            quarter = (row.get("quarter") or "").strip()
            if quarter:
                day = date.fromisoformat(quarter)
                out.years[cik].add(day.year)
                name = (row.get("name") or "").strip()
                if name:
                    out.names.setdefault(cik, []).append((day, name))
    for names in out.names.values():
        names.sort()
    return out


@dataclass(frozen=True)
class Document:
    file: int
    row: int
    sequence: int
    type: str
    filename: str
    n_tokens: int
    text_sha256: str

    @property
    def name(self) -> str:
        """The file name, or the one ``filings-markdown`` gives a document that has none."""
        return self.filename or f"doc{self.sequence}.txt"


@dataclass(frozen=True)
class PlannedFiling:
    """One filing for one company. ``wanted``: the documents to import, the main one first;
    ``documents``: all of the filing's; ``prior``: the row already in the manifest."""

    cik: str
    accession: str
    form: str
    filing_date: date
    ciks: tuple[str, ...]
    documents: tuple[Document, ...]
    wanted: tuple[Document, ...]
    prior: FilingRecord | None = field(default=None, compare=False)

    @property
    def file(self) -> int:
        return self.wanted[0].file

    @property
    def doc_id(self) -> str:
        return FilingRecord(cik=self.cik, form_type=FormType.A1, sec_form=self.form,
                            accession=self.accession).doc_id


@dataclass
class Plan:
    filings: list[PlannedFiling] = field(default_factory=list)  # to import, by data file
    refused: list[tuple[PlannedFiling, str]] = field(default_factory=list)
    #: found, held, held_without_text, up_to_date, date_conflicts, without_cik.
    counts: Counter = field(default_factory=Counter)
    date_conflicts: list[dict] = field(default_factory=list)
    companies_absent: list[str] = field(default_factory=list)
    #: (company, year) without an original annual report in the dataset.
    holes: list[tuple[str, int]] = field(default_factory=list)

    def files(self) -> list[int]:
        return sorted({p.file for p in self.filings})

    def download_bytes(self, files: Iterable[DataFile]) -> int:
        needed = set(self.files())
        return sum(f.size for f in files if f.number in needed)


def dataset_id(config: Config) -> str:
    """How a text of the dataset is marked: ``kl3m-data-edgar-10-k@db0a4540aaf4``."""
    return f"{config.open_10k_dataset.rsplit('/', 1)[-1]}@{config.open_10k_revision[:12]}"


def choose_documents(form: str, documents: tuple[Document, ...],
                     exhibit_types: Collection[str]) -> tuple[Document, ...]:
    """The main document (every one typed as the form, else the first that is not an exhibit),
    then the exhibits of ``exhibit_types``, by sequence. Empty without a main document."""
    typed = [d for d in documents if d.type.strip().upper() == form.upper()]
    main = typed or [d for d in documents if not d.type.strip().upper().startswith("EX")][:1]
    if not main:
        return ()
    return (*main, *(d for d in documents if d not in main and _type_matches(d.type, exhibit_types)))


def _filings(config: Config, ciks: list[str], *, data_files: list[DataFile],
             years: tuple[int | None, int | None]) -> tuple[list[tuple], int]:
    """The dataset's filings naming one of ``ciks``, documents by sequence, and the number of
    filings in scope that name no company at all."""
    numbers = [f.number for f in data_files]
    missing = [n for n in numbers if not index_file(config, n).is_file()]
    if missing or not numbers:
        raise IndexMismatch(f"data files not indexed: {missing or 'all'} (run `open-10k index`)")
    paths = [str(index_file(config, n)) for n in numbers]
    forms = [f + tail for f in config.open_10k_forms for tail in ("", "/A")]
    low, high = years
    con = duckdb.connect()
    try:
        con.execute("CREATE TEMP TABLE rows AS SELECT * FROM read_parquet(?) WHERE list_contains(?, form) "
                    "AND year(filing_date) BETWEEN ? AND ?", [paths, forms, low or 0, high or 9999])
        twice = con.execute("SELECT accession, sequence FROM rows GROUP BY ALL HAVING count(*) > 1 "
                            "LIMIT 1").fetchone()
        if twice:
            raise IndexMismatch(f"the index holds document {twice[1]} of {twice[0]} twice")
        anonymous = con.execute(
            "SELECT count(DISTINCT accession) FROM rows WHERE len(ciks) = 0").fetchone()[0]
        found = con.execute(
            "SELECT accession, any_value(form), any_value(filing_date), any_value(ciks), "
            "list({'file': file, 'row': row, 'sequence': sequence, 'type': document_type, "
            "'filename': filename, 'n_tokens': n_tokens, 'text_sha256': text_sha256} "
            "ORDER BY sequence) FROM rows WHERE list_has_any(ciks, ?) GROUP BY accession "
            "ORDER BY min(file), min(row)", [ciks]).fetchall()
    finally:
        con.close()
    return found, anonymous


def make_plan(config: Config, storage: Storage, members: Members, *, data_files: list[DataFile],
              years: tuple[int | None, int | None] = (None, None),
              files: Collection[int] | None = None, overwrite: bool = False,
              fill_existing: bool = False) -> Plan:
    """What an import would do. ``data_files`` is the dataset's list (``Hub.files``): every one
    must be indexed, or :class:`IndexMismatch`. ``files`` keeps the filings of some data files only; the
    documents of a filing are read from the whole index all the same, for a filing may span two.

    A filing whose Markdown is the SEC's (ours) is ``held``: never touched, whatever the options.
    A row without Markdown is ``held_without_text`` and left alone, unless ``fill_existing``. A
    dataset text already on disk with its hashes, of this revision and with the same documents,
    is ``up_to_date``, unless ``overwrite``."""
    plan, asked = Plan(), set(members.ciks)
    found, plan.counts["without_cik"] = _filings(config, members.ciks, years=years,
                                                    data_files=data_files)
    manifests: dict[str, dict[str, FilingRecord]] = {}
    originals: dict[str, set[int]] = {}
    for accession, form, day, ciks, docs in found:
        documents = tuple(Document(**d) for d in docs)
        wanted = choose_documents(form, documents, config.open_10k_exhibit_types)
        for cik in dict.fromkeys(c for c in ciks if c in asked):
            seen = originals.setdefault(cik, set())
            if not form.endswith("/A"):
                seen.add(day.year)
            if files is not None and not {d.file for d in wanted or documents} & set(files):
                continue
            planned = PlannedFiling(cik, accession, form, day, tuple(ciks), documents, wanted)
            plan.counts["found"] += 1
            if cik not in manifests:
                manifests[cik] = storage.load_manifest(cik, strict=config.manifest_file(cik).exists())
            prior = manifests[cik].get(planned.doc_id)
            if prior is not None:
                if prior.filing_date != day:
                    plan.counts["date_conflicts"] += 1
                    plan.date_conflicts.append({
                        "cik": cik, "accession": accession, "dataset": day.isoformat(),
                        "ours": prior.filing_date.isoformat() if prior.filing_date else None})
                state = _held(config, prior, wanted, overwrite, fill_existing)
                if state:
                    plan.counts[state] += 1
                    continue
            planned = PlannedFiling(cik, accession, form, day, tuple(ciks), documents, wanted, prior)
            if not wanted:
                plan.refused.append((planned, "no_primary"))
            elif len({d.file for d in wanted}) > 1:
                plan.refused.append((planned, "split_across_files"))
            else:
                plan.filings.append(planned)
    plan.filings.sort(key=lambda p: (p.file, p.wanted[0].row, p.cik))
    plan.companies_absent = [c for c in members.ciks if c not in originals]
    plan.holes = _holes(members, originals, years)
    return plan


def _held(config: Config, prior: FilingRecord, wanted: tuple[Document, ...], overwrite: bool,
          fill_existing: bool) -> str | None:
    source = prior.markdown_source
    if source == "sec":
        return "held"
    if source is None:
        return None if fill_existing else "held_without_text"
    imported = [s for s in prior.sources or () if s.get("kept") == "markdown"]
    # Read again, once: a row of a version that did not search for the original (its line does not
    # say what is proven either), and a text whose search was turned off and now is on.
    searched = all("text_restored" in s and (s["text_restored"] is not None
                                             or config.open_10k_restore_max_tries < 1)
                   for s in imported)
    same = (source == dataset_id(config) and searched
            and {s["seq"] for s in imported} == {d.sequence for d in wanted})
    return "up_to_date" if same and not overwrite and _up_to_date(config, prior) else None


def _holes(members: Members, originals: dict[str, set[int]],
           years: tuple[int | None, int | None]) -> list[tuple[str, int]]:
    """Company-years of a dated list without an original annual report filed that year; without
    dates, the years missing between a company's first and last report."""
    low, high = years[0] or 0, years[1] or 9999
    out = []
    for cik in members.ciks:
        seen = originals.get(cik, set())
        expected = members.years.get(cik) or (set(range(min(seen), max(seen))) if seen else set())
        out += [(cik, y) for y in sorted(expected - seen) if low <= y <= high]
    return out
