"""The manifest artefact ``markdown`` (first in the vault preference) and the extras that
travel with it: ``sections_path``, ``accepted_at`` and the ``sources`` inventory."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from company_corpus.config import (DEFAULT_VAULT_ARTIFACT_PREFERENCE, STICKY_MANIFEST_FIELDS,
                                   VAULT_ARTIFACT_KINDS, Config)
from company_corpus.filings_md.index import parse_index_page
from company_corpus.models import FilingRecord
from company_corpus.storage import Storage
from company_corpus.taxonomy import FormType

from .contract.support import check, reasons, record

FIXTURES = Path(__file__).parent / "fixtures" / "filings_md"
OLD_PREFERENCE = ("pdf", "text")


def _with_markdown(form_type=FormType.A1, **kw) -> FilingRecord:
    rec = record(form_type, **kw)
    d = f"raw/{rec.cik}/{form_type.code}/2024/{rec.doc_id}"
    rec.markdown_path = f"{d}.md"
    rec.markdown_sha256 = "c" * 64
    rec.sections_path = f"{d}.sections.json"
    rec.accepted_at = "2024-11-01T18:04:32+00:00"
    return rec


def _sources_of_2024() -> list[dict]:
    """The inventory of the 2024 index fixture: one entry per index row."""
    html = (FIXTURES / "index_2024.htm").read_text("utf-8")
    docs = parse_index_page(html, base_url="https://www.sec.gov/Archives/edgar/data/1/2/")
    out = []
    for i, d in enumerate(docs):
        text = d.name.endswith((".htm", ".txt")) and "XBRL" not in d.type
        out.append({"seq": d.sequence, "type": d.type, "name": d.name, "url": d.url,
                    "sha256": f"{i:064x}" if text else None, "bytes": 1000 + i,
                    "kept": "markdown" if text else "skipped"})
    return out


def test_configuration_knows_markdown_first():
    assert "markdown" in VAULT_ARTIFACT_KINDS
    assert DEFAULT_VAULT_ARTIFACT_PREFERENCE == ("markdown", "pdf", "text")
    for name in ("markdown_path", "markdown_sha256", "sections_path"):
        assert name in STICKY_MANIFEST_FIELDS
    for name in ("sources", "accepted_at"):
        assert name not in STICKY_MANIFEST_FIELDS
    Config(vault_artifact_preference=("markdown", "text"))


@pytest.mark.parametrize("form_type", [FormType.A1, FormType.B1], ids=lambda ft: ft.code)
def test_a1_with_pdf_and_markdown_offers_markdown(form_type):
    row = _with_markdown(form_type).to_row()
    assert row["local_path"].endswith(".md")
    assert row["mime_type"] == "text/markdown"
    assert row["sha256"] == "c" * 64
    assert row["sections_path"].endswith(".sections.json")
    assert row["accepted_at"] == "2024-11-01T18:04:32+00:00"


@pytest.mark.parametrize("pdf", [True, False], ids=["pdf-only", "text-only"])
@pytest.mark.parametrize("form_type", [FormType.A1, FormType.B1], ids=lambda ft: ft.code)
def test_record_without_markdown_unchanged(form_type, pdf):
    rec = record(form_type, pdf_path=None if not pdf else record(form_type).pdf_path)
    before = rec.to_row(artifact_preference=OLD_PREFERENCE)
    after = rec.to_row()
    new = ("markdown_path", "markdown_sha256", "sections_path", "accepted_at", "sources")
    assert after == before
    assert list(after) == list(before)
    assert not set(new) & set(after)
    assert after["local_path"] == before["local_path"]
    assert after["mime_type"] == before["mime_type"]
    assert after["sha256"] == before["sha256"] == "a" * 64
    assert (after["mime_type"] == "application/pdf") is pdf


def test_markdown_pointer_is_sticky(config):
    st = Storage(config)
    st.save_records([_with_markdown()], dry_run=False)
    fresh = record(FormType.A1, title="corrected")
    for name in ("markdown_path", "markdown_sha256", "sections_path"):
        assert getattr(fresh, name) is None
    st.save_records([fresh], dry_run=False)
    kept = next(iter(st.load_manifest("320193").values()))
    assert kept.markdown_path.endswith(".md")
    assert kept.markdown_sha256 == "c" * 64
    assert kept.sections_path.endswith(".sections.json")
    assert kept.title == "corrected"


def test_accepted_at_and_sources_are_refreshable(config):
    st = Storage(config)
    st.save_records([_with_markdown(sources=[{"seq": 1}])], dry_run=False)
    newer = _with_markdown()
    newer.accepted_at = None
    st.save_records([newer], dry_run=False)
    kept = next(iter(st.load_manifest("320193").values()))
    assert (kept.accepted_at, kept.sources) == (None, None)


def test_roundtrip_accepted_at_and_sections_path():
    rec = _with_markdown()
    back = FilingRecord.from_row(rec.to_row())
    assert (back.markdown_path, back.markdown_sha256, back.sections_path, back.accepted_at) == (
        rec.markdown_path, rec.markdown_sha256, rec.sections_path, rec.accepted_at)
    assert back.to_row() == rec.to_row()


def test_a_row_without_the_new_fields_reads_back_as_none():
    row = record(FormType.A1).to_row()
    for name in ("markdown_path", "markdown_sha256", "sections_path", "accepted_at", "sources"):
        row.pop(name, None)
    back = FilingRecord.from_row(row)
    assert (back.markdown_path, back.sections_path, back.accepted_at, back.sources) == (
        None, None, None, None)


def test_sources_inventory_lists_every_document():
    sources = _sources_of_2024()
    docs = parse_index_page((FIXTURES / "index_2024.htm").read_text("utf-8"),
                            base_url="https://www.sec.gov/Archives/edgar/data/1/2/")
    assert len(sources) == len(docs) > 1
    assert {s["kept"] for s in sources} <= {"markdown", "skipped"}
    assert any(s["kept"] == "skipped" and s["sha256"] is None for s in sources)
    assert any(s["kept"] == "markdown" and s["sha256"] for s in sources)
    row = _with_markdown(sources=sources).to_row()
    assert row["sources"] == sources
    back = FilingRecord.from_row(json.loads(json.dumps(row)))
    assert back.sources == sources
    assert back.to_row()["sources"] == sources


def test_vault_contract_check_passes():
    row = _with_markdown(sources=_sources_of_2024()).to_row()
    checked = check(row, transition=False)
    assert reasons(checked.refusals) == []
    assert reasons(checked.notices) == []
    assert checked.columns["mime_type"] == "text/markdown"
    assert checked.columns["local_path"].endswith(".md")
