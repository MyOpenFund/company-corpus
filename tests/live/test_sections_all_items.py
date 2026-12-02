"""``all_items_rules``: every Item of a form named, the default rules untouched (RAG chantier 2)."""
from company_corpus.live.documents import SECTION_RULES, all_items_rules, find_sections

from .test_documents import REF, _doc

TENK_KEYS = "1 1A 1B 1C 2 3 4 5 6 7 7A 8 9 9A 9B 9C 10 11 12 13 14 15 16".split()


def test_all_items_names_every_10k_item():
    assert all_items_rules("10-K").emitted == tuple(f"Item {k}" for k in TENK_KEYS)


def test_all_items_resolves_variants_and_amendments():
    assert all_items_rules("10-K405").emitted == all_items_rules("10-K/A").emitted
    assert "Part II Item 2" in all_items_rules("10-Q").emitted
    assert all_items_rules("8-K") is None


def test_default_rules_unchanged():
    assert SECTION_RULES["10-K"].emitted == ("Item 1", "Item 1A", "Item 7", "Item 7A", "Item 8")


def test_find_sections_with_all_items():
    md = _doc("tenk.htm").markdown
    got = find_sections(md, "10-K", rules=all_items_rules("10-K"))
    names = [s.name for s in got]
    assert {"Item 1", "Item 1A", "Item 7", "Item 8"} <= set(names)
    assert len(names) > 5
    ordered = sorted(got, key=lambda s: s.start)
    assert list(got) == ordered
    assert all(a.end <= b.start for a, b in zip(ordered, ordered[1:]))
    # Default sections are a subset: naming more items never moves a default boundary start.
    default = {s.name: s.start for s in find_sections(md, "10-K")}
    assert all(next(s for s in got if s.name == n).start == start for n, start in default.items())


def test_missing_item_is_absent_not_invented():
    body = "\n\n".join(
        f"## Item {k}. Title {k}\n\n" + ("Text of the item. " * 40)
        for k in ["1", "1A", "1B", "2", "3", "7", "7A", "8"])
    got = {s.name for s in find_sections(body, "10-K", rules=all_items_rules("10-K"))}
    assert {"Item 1", "Item 1A", "Item 1B", "Item 2", "Item 3", "Item 7", "Item 7A", "Item 8"} <= got
    assert "Item 1C" not in got
    assert "Item 9A" not in got
