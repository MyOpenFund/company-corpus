"""SEC XBRL company-facts source (structured financials, family F1).

Fetches ``https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json`` and
turns it into one curated :class:`~company_corpus.financials.PeriodSummary` per
reporting period. Point-in-time issuer naming reuses the submissions API's
``formerNames`` (company facts only carry the current name).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from ..config import normalize_cik
from ..concepts.summaries import f1_coverage
from ..financials import PeriodSummary, attach_ttm_metrics, build_period_summaries
from ..naming import name_as_of, parse_former_names
from ..opendata.statements import filing_sics, load_statements, normalize_sic, sic_as_of
from .base import Source
from .edgar_submissions import SUBMISSIONS_URL

COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"


class EdgarXBRL(Source):
    """Yield per-period financial summaries for a CIK from XBRL company facts."""

    name = "edgar_xbrl"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.coverage: Counter = Counter()

    def companyfacts(self, cik: str) -> dict | None:
        url = COMPANYFACTS_URL.format(cik=normalize_cik(cik))
        try:
            return self.fetcher.get_json(url)
        except Exception as exc:  # noqa: BLE001 - record and skip this CIK
            self._record_error("companyfacts", url, exc)
            return None

    def _former_names(self, cik: str):
        """Best-effort formerNames from the submissions API (for point-in-time names)."""
        url = SUBMISSIONS_URL.format(cik=normalize_cik(cik))
        try:
            data = self.fetcher.get_json(url)
        except Exception:  # noqa: BLE001 - non-fatal; fall back to current name
            return ""
        return data

    def period_summaries(
        self, cik: str, *, since_year: int | None = None, until_year: int | None = None
    ) -> tuple[dict | None, list[PeriodSummary]]:
        """Return ``(raw_companyfacts, [PeriodSummary, ...])`` for a CIK."""
        facts = self.companyfacts(cik)
        if not facts:
            return None, []

        current = facts.get("entityName", "")
        subs = self._former_names(cik)
        former = parse_former_names(subs.get("formerNames")) if isinstance(subs, dict) else []
        sic = subs.get("sic") if isinstance(subs, dict) else None

        def name_for_date(d):
            return name_as_of(d, current, former)

        statements = load_statements(self.config, cik)
        if statements is None:
            self.coverage["statements_missing"] += 1
            statements = []
        elif not statements:
            # A file with no position (an issuer absent from the bulk files): read like a
            # missing one, but counted apart so the F1 prune can tell it from a real read.
            self.coverage["statements_empty"] += 1
        summaries = build_period_summaries(
            facts, company=current, company_current=current,
            name_for_date=name_for_date, since_year=since_year, until_year=until_year,
            sic=sic, statements=statements,
        )
        self._point_in_time_sic(summaries, statements, current=sic)
        attach_ttm_metrics(facts, summaries, statements=statements)
        self.coverage.update(f1_coverage(facts, statements))
        return facts, summaries

    def _point_in_time_sic(self, summaries, statements, *, current) -> None:
        """Each summary's SIC as of the filing that dates it (TASK-178, ``sic_as_of``), before
        the TTM and the sector flags read it; else ``Config.f1_sic_fallback``. A restated block
        (TASK-62) takes the code as of its own first filing. Counted per block: ``sic:filing``,
        ``sic:earlier``, ``sic:current_fallback``, ``sic:unknown``."""
        sics, current = filing_sics(statements), normalize_sic(current)
        blocks = [x for s in summaries for x in (s, s.restated) if x is not None]
        for s in blocks:   # a restated block (TASK-62) has its own first filing and date
            code, how = sic_as_of(sics, s.accession, s.publication_date)
            if code is None and self.config.f1_sic_fallback == "current" and current is not None:
                code, how = current, "current_fallback"
            elif code is None:
                s.sector_known, how = False, "unknown"
            s.sic = code
            self.coverage[f"sic:{how}"] += 1

    # Uniform Source surface (kept for symmetry with other sources).
    def discover(
        self, cik: str, *, since_year: int | None = None, until_year: int | None = None
    ) -> Sequence[PeriodSummary]:
        return self.period_summaries(cik, since_year=since_year, until_year=until_year)[1]
