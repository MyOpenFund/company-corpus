import hashlib
import re
from pathlib import Path

import pytest

from company_corpus.financials import CONCEPTS_BY_KEY, summaries_from_flat
from company_corpus.xbrl import IFRS_CONCEPTS, IFRS_CONCEPTS_BY_KEY

FIX = Path(__file__).parent / "fixtures"


def test_keys_are_a_subset_of_the_sec_keys():
    # Every IFRS key must reuse a SEC curated key, so the shared engine + derived
    # metrics line up and the two pillars are directly comparable.
    assert set(IFRS_CONCEPTS_BY_KEY) <= set(CONCEPTS_BY_KEY)


def test_headline_mappings_present():
    assert IFRS_CONCEPTS_BY_KEY["revenue"].tags[0] == "Revenue"
    assert IFRS_CONCEPTS_BY_KEY["net_income"].tags == ("ProfitLossAttributableToOwnersOfParent", "ProfitLoss")
    assert IFRS_CONCEPTS_BY_KEY["assets"].instant is True
    assert IFRS_CONCEPTS_BY_KEY["equity"].tags[0] == "EquityAttributableToOwnersOfParent"
    assert all(c.tags for c in IFRS_CONCEPTS)  # no empty fallback lists


# ---------------------------------------------------------------------------
# Every tag exists in the taxonomy
# ---------------------------------------------------------------------------

_NAME_HASHES = frozenset(
    line for line in (FIX / "eu" / "ifrs_full_2024-03-27_names.txt").read_text().splitlines()
    if not line.startswith("#"))


def _exists(name: str) -> bool:
    """Whether ``name`` is an element of the official ifrs-full 2024-03-27 core schema."""
    return hashlib.sha256(name.encode()).hexdigest()[:8] in _NAME_HASHES


def test_the_name_list_tells_real_elements_from_invented_ones():
    assert len(_NAME_HASHES) == 5328
    assert all(map(_exists, ("Assets", "LongtermBorrowings", "ShorttermBorrowings")))
    assert not any(map(_exists, ("NoncurrentBorrowings", "CurrentBorrowings", "CurrentTradePayables")))


def test_every_tag_of_the_pack_exists_in_the_ifrs_taxonomy():
    assert [(c.key, t) for c in IFRS_CONCEPTS for t in c.tags if not _exists(t)] == []


def test_the_danish_fixture_uses_real_elements_only():
    xml = (FIX / "dk" / "dk_esef_slice.xml").read_text()
    names = set(re.findall(r"<ifrs-full:(\w+)", xml))
    assert names and [n for n in sorted(names) if not _exists(n)] == []


# ---------------------------------------------------------------------------
# Total debt from the lines a filer shows
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("lines,expected", [
    # Carlsberg: two lines.
    ({"LongtermBorrowings": 700, "ShorttermBorrowings": 300}, 1000),
    # AstraZeneca: the current line includes the current portion of long-term borrowings.
    ({"LongtermBorrowings": 700, "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings": 400}, 1100),
    # Two separate current lines, with or without their total.
    ({"LongtermBorrowings": 700, "ShorttermBorrowings": 300, "CurrentPortionOfLongtermBorrowings": 100}, 1100),
    ({"LongtermBorrowings": 700, "ShorttermBorrowings": 300, "CurrentPortionOfLongtermBorrowings": 100,
      "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings": 400}, 1100),
    # ``Borrowings`` is everything: never added to a part of itself.
    ({"Borrowings": 1000}, 1000),
    ({"Borrowings": 1000, "ShorttermBorrowings": 300}, 1000),
    ({"Borrowings": 1000, "LongtermBorrowings": 700, "ShorttermBorrowings": 300}, 1000),
])
def test_total_debt_adds_each_line_once(lines, expected):
    def point(tag, val, **period):
        return [{"val": val, "end": "2024-12-31", "unit": "DKK", "tag": tag, **period}]

    flat = {tag: point(tag, val) for tag, val in lines.items()}
    flat["Revenue"] = point("Revenue", 5000, start="2024-01-01")
    (s,) = summaries_from_flat(flat, concepts=IFRS_CONCEPTS, company="X", company_current="X",
                               sector_known=False, debt_rule="concepts")
    assert s.derived["total_debt"]["value"] == expected
    # A total is not the non-current part.
    assert s.values.get("long_term_debt", {}).get("value") == lines.get("LongtermBorrowings")
