"""The manifest artefact ``markdown`` (first in the vault preference) and the extras that
travel with it: ``sections_path``, ``accepted_at`` and the ``sources`` inventory."""
from __future__ import annotations

import hashlib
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
    for name in ("sources", "accepted_at", "primary_sha256"):
        assert name in STICKY_MANIFEST_FIELDS
    Config(vault_artifact_preference=("markdown", "text"))


@pytest.mark.parametrize("form_type", [FormType.A1, FormType.B1], ids=lambda ft: ft.code)
def test_a1_with_pdf_and_markdown_offers_markdown(form_type):
    row = _with_markdown(form_type).to_row()
    assert row["local_path"].endswith(".md")
    assert row["mime_type"] == "text/markdown"
    assert row["sha256"] == "c" * 64
    assert row["primary_sha256"] == "a" * 64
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
    assert "primary_sha256" not in after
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


def test_accepted_at_and_sources_are_kept_when_empty_and_refreshed_when_set(config):
    st = Storage(config)
    old = [{"seq": 1, "kept": "markdown"}]
    st.save_records([_with_markdown(sources=old)], dry_run=False)
    # a later discovery: fresh record, both empty -> stored values survive
    st.save_records([record(FormType.A1, title="corrected")], dry_run=False)
    kept = next(iter(st.load_manifest("320193").values()))
    assert (kept.accepted_at, kept.sources) == ("2024-11-01T18:04:32+00:00", old)
    # a non-empty incoming value wins
    newer = _with_markdown(sources=[{"seq": 2, "kept": "skipped"}])
    newer.accepted_at = "2024-11-02T09:00:00+00:00"
    st.save_records([newer], dry_run=False)
    kept = next(iter(st.load_manifest("320193").values()))
    assert (kept.accepted_at, kept.sources) == ("2024-11-02T09:00:00+00:00",
                                                [{"seq": 2, "kept": "skipped"}])


def test_primary_hash_survives_a_roundtrip_with_markdown_chosen():
    rec = _with_markdown()
    row = rec.to_row()
    assert row["sha256"] == "c" * 64 and row["primary_sha256"] == "a" * 64
    back = FilingRecord.from_row(json.loads(json.dumps(row)))
    assert back.primary_sha256 == "a" * 64
    assert back.markdown_sha256 == "c" * 64
    assert back.to_row() == row
    assert back.to_row(artifact_preference=OLD_PREFERENCE)["sha256"] == "a" * 64


def test_primary_hash_survives_a_storage_save_and_load(config):
    st = Storage(config)
    rec = _with_markdown()
    st.save_records([rec], dry_run=False)
    loaded = next(iter(Storage(config).load_manifest("320193").values()))
    assert loaded.primary_sha256 == "a" * 64
    assert loaded.to_row(artifact_preference=OLD_PREFERENCE)["sha256"] == "a" * 64
    # saving the loaded records again changes nothing
    assert Storage(config).save_records([loaded], dry_run=False).unchanged == 1
    again = next(iter(Storage(config).load_manifest("320193").values()))
    assert again.primary_sha256 == "a" * 64


def test_verify_hash_reports_no_primary_mismatch_with_markdown_rows(config, sample_submission):
    from tests.test_verify import _Fetcher, _rec
    from company_corpus.verify import verify
    st = Storage(config)
    rec = _rec()
    st.fetch_and_store(rec, _Fetcher(sample_submission))
    rec.markdown_path = rec.text_path  # a real file on disk
    # its real hash: verify --hash re-hashes the Markdown too
    rec.markdown_sha256 = hashlib.sha256((config.data_dir / rec.text_path).read_bytes()).hexdigest()
    rec.sections_path = rec.primary_path  # the four Markdown fields travel together
    rec.sections_sha256 = hashlib.sha256((config.data_dir / rec.primary_path).read_bytes()).hexdigest()
    st.save_records([rec], dry_run=False)
    assert verify(config, check_hashes=True) == []
    # a load + save cycle must not turn the stored primary hash into the Markdown one
    st.save_records(list(st.load_manifest("320193").values()), dry_run=False)
    findings = verify(config, check_hashes=True)
    assert [f.kind for f in findings if f.kind == "primary-hash-mismatch"] == []


def test_markdown_without_its_hash_is_not_chosen():
    rec = _with_markdown()
    rec.markdown_sha256 = None
    row = rec.to_row()
    assert row["local_path"].endswith(".pdf")
    assert row["mime_type"] == "application/pdf"
    assert row["sha256"] == "a" * 64
    assert "primary_sha256" not in row and "markdown_sha256" not in row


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


def test_accepted_at_has_the_same_key_position_set_or_null():
    rec = _with_markdown()
    rec.sources = _sources_of_2024()
    known = list(rec.to_row())
    rec.accepted_at = None
    row = rec.to_row()
    assert row["accepted_at"] is None
    assert list(row) == known
    assert known.index("accepted_at") < known.index("sources")
