from __future__ import annotations

import hashlib
import unicodedata

import pytest

from company_corpus.open10k import restore
from company_corpus.open10k.restore import restore_text


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def back(original, *, max_tries=40, text_sha256=None):
    normalised = unicodedata.normalize("NFKC", original)
    assert normalised != original
    return restore_text(normalised, text_sha256=text_sha256 or sha(original), max_tries=max_tries)


@pytest.mark.parametrize("original", [
    "Yes ¨ No x ¨",
    "a non\u2011bank subsidiary",
    "5½% Notes due 2012, 8¾% Notes, 7⅛% Notes and 1⅒",
    "Windows™ and (Azure)™, Office 365™.",
    "ATMs, an ATM network, HTM securities, COMMITMENTS and Presidio™",
    "The price of the ™ mark",
    "Select℠ accounts at PRISM",
    "and so on…",
    "a list .... and more…",
    "5 µm",
    "¨ Yes, a 5½% Note of Acme™, non\u2011voting…",
])
def test_the_original_comes_back(original):
    assert back(original) == original


@pytest.mark.parametrize("original", ["VisionTM and Vision™", "SelectSM and Select℠"])
def test_two_spellings_of_one_mark_stay_unproven(original):
    assert back(original) is None


def test_every_fraction_of_unicode():
    for c in restore._FRACTIONS:
        assert back(f"rate {c} %") == f"rate {c} %"


def test_a_text_no_rule_explains_stays_unproven():
    assert back("a\u2003wide space, area in m²") is None


def test_a_wrong_hash_gives_nothing():
    assert back("5½% Notes™", text_sha256=sha("another text")) is None


@pytest.mark.parametrize("tries", [0, 1, 3])
def test_the_number_of_hashes_is_bounded(monkeypatch, tries):
    hashed = []
    real = hashlib.sha256
    monkeypatch.setattr(restore.hashlib, "sha256", lambda b: hashed.append(b) or real(b))
    assert restore_text("ATM SM ... TM 1\u20442 \u2010 \u0308", text_sha256="0" * 64, max_tries=tries) is None
    assert len(hashed) == tries


def test_the_likeliest_reading_is_tried_first():
    assert back("¨ non\u2011bank 5½% Acme™", max_tries=1) is not None
