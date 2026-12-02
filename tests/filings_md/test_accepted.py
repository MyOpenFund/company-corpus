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
    assert "0000320193-24-000081" in out and "0000320193-99-000043" in out


def test_z_is_utc_converted_to_new_york():
    out = acceptance_datetimes("320193", _fetcher(), clock_zone=NY)
    assert out["0000320193-24-000081"] == "2024-08-01T18:03:34-04:00"  # summer
    assert out["0000320193-26-000010"] == "2026-01-30T06:01:32-05:00"  # winter
    assert out["0000320193-26-000100"] == "2026-11-03T08:05:15-05:00"
    assert out["0000320193-13-000300"] == "2013-10-29T20:38:28-04:00"  # previous local day


def test_midnight_placeholder_is_none_and_configurable():
    out = acceptance_datetimes("320193", _fetcher(), clock_zone=NY)
    assert out["0000320193-99-000043"] is None and out["0000320193-01-500005"] is None
    out = acceptance_datetimes("320193", _fetcher(), clock_zone=NY, midnight_is_placeholder=False)
    assert out["0000320193-99-000043"] == "1999-12-22T00:00:00-05:00"


def test_missing_value_is_none():
    out = acceptance_datetimes("320193", _fetcher(), clock_zone=NY)
    assert out["0000320193-99-000001"] is None      # empty
    assert out["0000320193-25-000009"] is None      # unparsable
    assert out["0000320193-97-000002"] is None      # null


def _one(*stamps):
    payload = {"filings": {"recent": {"accessionNumber": [f"a{i}" for i in range(len(stamps))],
                                      "acceptanceDateTime": list(stamps)}, "files": []}}
    out = acceptance_datetimes(
        "1", FakeFetcher({"https://data.sec.gov/submissions/CIK0000000001.json": payload}), clock_zone=NY)
    return list(out.values())


def test_explicit_offset_honoured_and_zoneless_is_none():
    assert _one("2024-08-01T18:03:34-04:00", "2024-08-01T22:03:34+00:00",
                "2024-08-01T22:03:34", "2024-11-01") == [
        "2024-08-01T18:03:34-04:00", "2024-08-01T18:03:34-04:00", None, None]


def test_dst_switch_instants_exact():
    assert _one("2024-03-10T06:59:59.000Z", "2024-03-10T07:00:00.000Z",
                "2024-11-03T05:30:00.000Z", "2024-11-03T06:30:00.000Z") == [
        "2024-03-10T01:59:59-05:00", "2024-03-10T03:00:00-04:00",
        "2024-11-03T01:30:00-04:00", "2024-11-03T01:30:00-05:00"]


def test_fetcher_called_once_per_page():
    f = _fetcher()
    acceptance_datetimes("320193", f, clock_zone=NY)
    assert f.calls == [ROOT, PAGE]


def test_config_zone_default_and_validation():
    assert Config().accepted_at_zone == NY
    with pytest.raises(ValueError, match="accepted_at_zone"):
        Config(accepted_at_zone="Mars/Olympus")
