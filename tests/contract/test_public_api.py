"""The public surface of company-corpus (docs/PUBLIC_API.md) stays importable and keeps accepting
the calls myopenfund-mcp makes, so a refactor that would break the MCP fails here (spec 13 R6).

``PUBLIC`` holds ``(module, name, call)``: ``call`` is the number of positional arguments and the
keyword names the MCP passes at its call sites (myopenfund-mcp ``4ad0f28``, ``src/``), or None
for a name the MCP only imports (a constant, an exception, a type) or, for a class, never builds.
Where the MCP calls a name in several ways, each call is listed."""
from __future__ import annotations

import importlib
import inspect
import re
from pathlib import Path

import pytest

DOC = Path(__file__).parent.parent.parent / "docs" / "PUBLIC_API.md"


def call(positional: int = 0, *keywords: str) -> tuple[int, tuple[str, ...]]:
    return positional, keywords


PUBLIC: list[tuple[str, str, list | None]] = [
    ("company_corpus.config", "Config", [call(0), call(0, "contact")]),
    ("company_corpus.concepts.selection", "run_selection", [call(2)]),
    ("company_corpus.concepts", "store_summaries", None),
    ("company_corpus.concepts.store_summaries", "summaries_from_rows",
     [call(1, "company", "sector_known", "vintages", "q4_rule")]),
    ("company_corpus.concepts.store_summaries", "concept_catalog", [call(0)]),
    ("company_corpus.concepts.store_summaries", "metric_catalog", [call(0)]),
    ("company_corpus.concepts.quarters", "with_derived_quarters", [call(1)]),
    ("company_corpus.concepts.quarters", "hidden_semiannual", [call(1)]),
    ("company_corpus.concepts.quarters", "metrics_from_derived", [call(1)]),
    ("company_corpus.concepts.quarters", "FORMULA_Q2", None),
    # not called by the MCP yet: the calls its adoption of 0.5.0 would make
    ("company_corpus.concepts.quarters", "ambiguous_quarters", [call(1)]),
    ("company_corpus.concepts.quarters", "metrics_from_ambiguous", [call(2)]),
    ("company_corpus.concepts.quarters", "AMBIGUOUS", None),
    # not called by the MCP yet: the call its adoption makes (spec 13 R5)
    ("company_corpus.concepts.view", "fundamentals_rows", [call(2)]),
    ("company_corpus.concepts.view", "DERIVED_INPUT", None),
    ("company_corpus.concepts.view", "KIND_CONCEPT", None),
    ("company_corpus.concepts.view", "KIND_METRIC", None),
    ("company_corpus.concepts.view", "AMBIGUOUS", None),
    ("company_corpus.concepts.view", "AMBIGUOUS_INPUT", None),
    ("company_corpus.live.sec", "SecClient", [call(1, "max_rps", "timeout_s", "retries")]),
    ("company_corpus.live.sec", "SecGet", None),
    ("company_corpus.live.sec", "SecContactMissing", None),
    ("company_corpus.live.sec", "SecRefused", None),
    ("company_corpus.live.sec", "SecUnavailable", None),
    ("company_corpus.live.sec", "SecHttpError", None),
    ("company_corpus.live.sec", "SecNotFound", None),
    ("company_corpus.live.sec", "SecNotAFile", None),
    # not called by the MCP yet: the calls its adoption of the live entry point makes (TASK-66)
    ("company_corpus.live.sec", "is_sec_down", [call(1)]),
    ("company_corpus.live.issuer", "statement_positions",
     [call(2, "config", "now", "accessions", "on_sec_down")]),
    ("company_corpus.live.issuer", "StatementPositions", None),
    ("company_corpus.live.issuer", "select_filings", [call(1, "accessions")]),
    ("company_corpus.live.issuer", "issuer_tables",
     [call(2, "config", "now", "positions_from", "positions_to", "facts_max_age_s",
           "submissions_max_age_s", "positions_forms")]),
    ("company_corpus.live.issuer", "POSITIONS_FORMS", None),
    ("company_corpus.live.filings", "fetch_submissions", [call(2, "max_age_s", "now")]),
    ("company_corpus.live.filings", "list_filings", [call(1, "forms", "period_from", "period_to")]),
    ("company_corpus.live.filings", "FilingRef",
     [call(0, "cik", "accession", "form", "report_date", "filed", "accepted", "primary_document",
           "url", "doc_id")]),
    ("company_corpus.live.filings", "ARCHIVES", None),
    ("company_corpus.live.filings", "cik_to_path_int", [call(1)]),
    ("company_corpus.live.filings", "source_doc_id", [call(5)]),
    ("company_corpus.live.positions", "filing_positions", [call(2)]),
    ("company_corpus.opendata.statements", "statement_rows",
     [call(2, "acceptance", "manifest_doc_ids", "config", "now")]),
    ("company_corpus.opendata.submissions", "acceptance_times", [call(1)]),
    ("company_corpus.live.resolver", "resolver_rows", [call(1, "max_age_s")]),
    ("company_corpus.live.resolver", "former_name_rows", [call(1)]),
    ("company_corpus.live.documents", "filing_document", [call(2)]),
    ("company_corpus.live.documents", "FilingDocument", None),
    ("company_corpus.live.documents", "priority_sections", [call(1)]),
    # 0.6.0, not called by the MCP: the lean 10-K path (docs/FILINGS_MARKDOWN.md)
    ("company_corpus.live.documents", "all_items_rules", [call(1)]),
    ("company_corpus.filings_md", "filing_title", [call(4)]),
    ("company_corpus.filings_md", "refetch_sources", [call(1, "config", "fetcher", "out_dir", "names", "cik")]),
    ("company_corpus.filings_md", "RefetchMismatch", None),
]

_IDS = [f"{m}.{n}" for m, n, _ in PUBLIC]


def _resolve(module: str, name: str):
    mod = importlib.import_module(module)
    if not hasattr(mod, name):  # a submodule is an attribute only once imported
        importlib.import_module(f"{module}.{name}")
    return getattr(mod, name)


@pytest.mark.parametrize(("module", "name", "calls"), PUBLIC, ids=_IDS)
def test_every_public_name_imports(module, name, calls):
    assert _resolve(module, name) is not None


@pytest.mark.parametrize(("module", "name", "calls"),
                         [p for p in PUBLIC if p[2] is not None],
                         ids=[i for i, p in zip(_IDS, PUBLIC, strict=True) if p[2] is not None])
def test_signatures_accept_the_mcp_calls(module, name, calls):
    # bind, not bind_partial: a new required parameter would break the MCP's calls too
    sig = inspect.signature(_resolve(module, name))
    for positional, keywords in calls:
        sig.bind(*[object()] * positional, **{k: object() for k in keywords})


def _documented() -> list[tuple[str, str]]:
    rows = re.findall(r"^\| `([\w.]+)` \| `(\w+)` \|", DOC.read_text(encoding="utf-8"), re.M)
    assert rows, "no table rows parsed from PUBLIC_API.md"
    return rows


def test_list_matches_public_api_md():
    documented = _documented()
    assert len(documented) == len(set(documented)), "a name is listed twice in PUBLIC_API.md"
    assert sorted(documented) == sorted((m, n) for m, n, _ in PUBLIC)
