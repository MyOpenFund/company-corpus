import json
from pathlib import Path

import pytest

from company_corpus.config import Config
from company_corpus.filings_md.accepted import acceptance_datetimes

FIX = Path(__file__).parent.parent / "fixtures" / "filings_md"
ROOT = "https://data.sec.gov/submissions/CIK0000320193.json"
PAGE = "https://data.sec.gov/submissions/CIK0000320193-submissions-001.json"
NY = "America/New_York"


class FakeFetcher:
    def __init__(self, payloads):
        self.payloads, self.calls = payloads, []

    def get_json(self, url, **kw):
        self.calls.append(url)
        return self.payloads[url]


def _fetcher():
    return FakeFetcher({ROOT: json.loads((FIX / "submissions_recent.json").read_text()),
                        PAGE: json.loads((FIX / "submissions_page1.json").read_text())})


def test_recent_and_paged_files_merged():
    out = acceptance_datetimes("320193", _fetcher(), clock_zone=NY)
    assert "0000320193-24-000123" in out and "0000320193-98-000040" in out


def test_z_suffix_read_as_new_york():
    out = acceptance_datetimes("320193", _fetcher(), clock_zone=NY)
    assert out["0000320193-24-000123"] == "2024-11-01T06:01:36-04:00"  # summer
    assert out["0000320193-25-000008"] == "2025-01-30T16:30:00-05:00"  # winter
    assert out["0000320193-98-000040"] == "1998-12-04T00:00:00-05:00"


def test_missing_value_is_none():
    out = acceptance_datetimes("320193", _fetcher(), clock_zone=NY)
    assert out["0000320193-99-000001"] is None      # empty
    assert out["0000320193-25-000009"] is None      # unparsable
    assert out["0000320193-97-000002"] is None      # null


def test_fetcher_called_once_per_page():
    f = _fetcher()
    acceptance_datetimes("320193", f, clock_zone=NY)
    assert f.calls == [ROOT, PAGE]


def test_dst_switch_hour_does_not_raise():
    payload = {"filings": {"recent": {"accessionNumber": ["a", "b"], "acceptanceDateTime": [
        "2024-03-10T02:30:00.000Z", "2024-11-03T01:30:00.000Z"]}, "files": []}}
    out = acceptance_datetimes("1", FakeFetcher({"https://data.sec.gov/submissions/CIK0000000001.json": payload}),
                               clock_zone=NY)
    assert all(v is not None for v in out.values())


def test_config_zone_default_and_validation():
    assert Config().edgar_clock_zone == NY
    with pytest.raises(ValueError, match="edgar_clock_zone"):
        Config(edgar_clock_zone="Mars/Olympus")
