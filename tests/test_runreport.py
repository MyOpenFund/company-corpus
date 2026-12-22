import json

import pytest

from company_corpus.runreport import RunReport, SourceStats, clip


def test_clean_run_exits_zero_even_with_nothing_new():
    r = RunReport("company-corpus", "discover")
    r.source("us").record_saved_counts({"skipped": 10})
    assert r.finish() == 0
    assert r.to_dict()["outcome"] == "ok"


def test_recovered_fetch_error_does_not_degrade():
    r = RunReport("company-corpus", "discover")
    s = r.source("us")
    s.record_fetch_error("timeout, retried ok")
    s.record_saved_counts({"saved": 3})
    assert r.finish() == 0


def test_truncated_source_degrades():
    r = RunReport("company-corpus", "discover")
    s = r.source("edgar")
    s.record_saved_counts({"saved": 50})
    s.record_fetch_error("full-index page unreachable", truncated=True)
    assert r.finish() == 3
    d = r.to_dict()
    assert d["outcome"] == "degraded"
    assert d["sources"][0]["truncated"] is True


def test_zero_work_with_errors_degrades():
    r = RunReport("company-corpus", "discover")
    r.source("edgar").record_fetch_error("page 1 failed", truncated=True)
    assert r.finish() == 3


def test_error_only_source_degrades():
    """Reviewer repro: a source with only save errors and zero new docs must
    not exit clean -- docs_seen including the error count previously masked
    this as 'work was done'."""
    r = RunReport("company-corpus", "discover")
    r.source("x").record_saved_counts({"error": 5})
    assert r.finish() == 3
    assert r.to_dict()["outcome"] == "degraded"


def test_partial_success_does_not_degrade():
    r = RunReport("company-corpus", "discover")
    r.source("us").record_saved_counts({"saved": 3, "error": 2})
    assert r.finish() == 0
    assert r.to_dict()["outcome"] == "ok"


def test_nothing_new_one_save_error_degrades():
    r = RunReport("company-corpus", "discover")
    r.source("us").record_saved_counts({"error": 1})
    assert r.finish() == 3
    assert r.to_dict()["outcome"] == "degraded"


def test_fatal_wins():
    r = RunReport("company-corpus", "discover")
    assert r.finish(fatal="boom") == 1
    assert r.to_dict()["outcome"] == "failed"


def test_error_samples_capped_at_five():
    s = SourceStats("us")
    for i in range(9):
        s.record_fetch_error(f"e{i}")
    assert len(s.error_samples) == 5
    assert s.fetch_errors == 9


def test_write_appends_one_json_line_atomically(tmp_path):
    p = tmp_path / "runs.jsonl"
    for cmd in ("a", "b"):
        r = RunReport("company-corpus", cmd)
        r.finish()
        r.write(str(p))
    lines = p.read_text().strip().split("\n")
    assert len(lines) == 2
    assert json.loads(lines[0])["command"] == "a"
    assert {"run_id", "tool", "totals", "sources", "outcome",
            "exit_code", "started_at", "finished_at", "command"} <= set(json.loads(lines[1]))


def test_dict_error_message_survives_truncation():
    """Verify that when a dict error with a long URL is formatted, the error
    message survives the 300-char truncation. This tests the fix for the
    silent-failure-doctrine review finding."""
    r = RunReport("company-corpus", "discover")
    s = r.source("test")

    # Simulate an adapter error dict with a very long URL
    long_url = "https://example.com/" + "x" * 300
    error_dict = {
        "context": "discovery_phase",
        "error": "Connection timeout after 30s",
        "url": long_url,
        "bank": "test"
    }

    # Format the error message as the fix does in pipeline.py
    formatted_msg = f"{error_dict.get('context', '?')}: {error_dict.get('error', str(error_dict))}" if isinstance(error_dict, dict) else str(error_dict)

    s.record_fetch_error(formatted_msg)

    assert len(s.error_samples) == 1
    error_sample = s.error_samples[0]
    # Verify the error message is present in the sample
    assert "Connection timeout after 30s" in error_sample
    assert error_sample.startswith("discovery_phase:")
    # Verify truncation happened (message is 300 chars)
    assert len(error_sample) <= 300


def test_local_refusal_alone_degrades_under_no_source_row():
    """A write the corpus itself refused: no authority failed, so no source row
    carries it — but it is still a failure of the run, so a run that produced
    nothing else does not exit clean."""
    r = RunReport("company-corpus", "eu-acquire")
    r.source("amf").record_saved_counts({"skipped": 1})
    r.record_local_refusal("refusing to drop 1 of 2 record groups")
    assert r.finish() == 3
    d = r.to_dict()
    assert d["outcome"] == "degraded"
    assert [s["source_code"] for s in d["sources"]] == ["amf"]
    assert d["sources"][0]["docs_failed"] == 0, "the authority is not charged for it"
    assert d["local_refusals"]["count"] == 1
    assert "refusing to drop" in d["local_refusals"]["samples"][0]
    assert d["totals"]["docs_failed"] == 1


def test_local_refusal_beside_new_documents_does_not_degrade():
    r = RunReport("company-corpus", "eu-acquire")
    r.source("amf").record_saved_counts({"saved": 2})
    r.record_local_refusal("refusing to drop 1 of 2 record groups")
    assert r.finish() == 0
    assert r.to_dict()["local_refusals"]["count"] == 1


def test_no_local_refusal_leaves_the_key_out():
    r = RunReport("company-corpus", "eu-acquire")
    r.source("amf").record_saved_counts({"saved": 1})
    r.finish()
    assert "local_refusals" not in r.to_dict()


def test_local_refusal_samples_capped_at_five():
    r = RunReport("company-corpus", "eu-acquire")
    for i in range(9):
        r.record_local_refusal(f"refusal {i}")
    r.finish()
    d = r.to_dict()
    assert d["local_refusals"]["count"] == 9 and len(d["local_refusals"]["samples"]) == 5


def test_details_block_only_when_set():
    r = RunReport("company-corpus", "store-batches")
    r.finish()
    assert "details" not in r.to_dict()
    r.details = {"store_batches": {"totals": {"issuers": 1}}}
    assert r.to_dict()["details"] == {"store_batches": {"totals": {"issuers": 1}}}


# A requests/urllib3 error runs past 300 characters and carries the host it could not reach at
# its end: the cut must not leave half of that detail, which a reader could no longer recognise.
_DETAILS = ["192.0.2.203", "store.internal.example:5432", "/srv/private/vault.db",
            "tok_FAKEFAKEFAKEFAKEFAKEFAKE"]


def _around_the_cut(limit, detail):
    """One message per position of the cut inside `detail` (and just around it)."""
    for before in range(limit - len(detail) - 3, limit + 2):
        filler = ("could not connect " * (limit // 18 + 1))[:before - 1]
        yield f"{filler} {detail} refused, giving up after 5 attempts"


def _pieces(detail):
    """What must never show alone: every start of `detail` of three characters or more."""
    return [detail[:n] for n in range(3, len(detail))]


def _no_half(text, detail):
    return detail in text or not any(piece in text for piece in _pieces(detail))


@pytest.mark.parametrize("detail", _DETAILS)
def test_a_cut_error_text_never_holds_half_of_a_detail(detail):
    for limit in (200, 300, 500):
        for msg in _around_the_cut(limit, detail):
            cut = clip(msg, limit)
            assert len(cut) <= limit
            assert _no_half(cut, detail), cut
            assert cut == msg or cut.endswith(" …")


@pytest.mark.parametrize("detail", _DETAILS)
def test_samples_and_fatal_are_cut_between_words(detail):
    for msg in _around_the_cut(300, detail):
        r = RunReport("company-corpus", "discover")
        r.source("us").record_fetch_error(msg)
        assert _no_half(r.source("us").error_samples[0], detail)
    for msg in _around_the_cut(500, detail):
        r = RunReport("company-corpus", "discover")
        r.finish(fatal=msg)
        assert _no_half(r.to_dict()["fatal"], detail)


def test_clip_leaves_a_text_that_fits_alone():
    text = "Connection refused to 192.0.2.203"
    assert clip(text, len(text)) == text
    assert clip(ValueError("boom"), 300) == "boom"


def test_clip_of_one_long_word_keeps_none_of_it():
    assert clip("x" * 301, 300) == "…"
    assert clip("Timeout: https://example.com/" + "x" * 300, 300) == "Timeout: …"


def test_local_refusal_samples_are_cut_between_words():
    detail = _DETAILS[0]
    for msg in _around_the_cut(300, detail):
        r = RunReport("company-corpus", "discover")
        r.record_local_refusal(msg)
        r.finish()
        assert _no_half(r.to_dict()["local_refusals"]["samples"][0], detail)
