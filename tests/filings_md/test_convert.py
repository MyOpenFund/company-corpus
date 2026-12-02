from pathlib import Path

import pytest

import company_corpus.filings_md.convert as convert_mod
from company_corpus.filings_md import ConversionRefused, convert_document, visible_words

FIX = Path(__file__).parent.parent / "fixtures" / "filings_md"
KW = dict(max_html_bytes=20_000_000, min_word_ratio=0.98)


def _small():
    return (FIX / "primary_small.htm").read_bytes()


def test_html_converted_and_ratio_close_to_one():
    out = convert_document("primary_small.htm", _small(), **KW)
    assert out.ratio >= 0.98
    assert "| " in out.markdown
    assert out.source_words > 40 and out.markdown_words > 0


def test_hidden_and_ix_header_not_counted():
    out = convert_document("primary_small.htm", _small(), **KW)
    assert "hiddenblock" not in out.markdown and "HIDDENHEADERWORD" not in out.markdown
    plain = b"<html><body><p>one two three</p></body></html>"
    hidden = (b"<html><body><ix:header>a b c d</ix:header><div style='display:none'>e f g</div>"
              b"<p>one two three</p></body></html>")
    assert visible_words(plain) == visible_words(hidden) == 3


def test_low_ratio_refused(monkeypatch):
    def half(html, *, max_html_bytes):
        return "\n\n".join(["alpha beta gamma delta"] * 5)

    monkeypatch.setattr(convert_mod, "html_to_markdown", half)
    html = ("<html><body>" + "<p>alpha beta gamma delta</p>" * 10 + "</body></html>").encode()
    with pytest.raises(ConversionRefused) as e:
        convert_document("a.htm", html, **KW)
    assert e.value.reason == "low_word_ratio"
    assert e.value.ratio == pytest.approx(0.5, abs=0.02)


def test_too_large_refused_not_truncated():
    big = b"<html><body><p>" + b"word " * 4_300_000 + b"</p></body></html>"
    assert len(big) > 20_000_000
    with pytest.raises(ConversionRefused) as e:
        convert_document("big.htm", big, **KW)
    assert e.value.reason == "too_large"


def test_txt_kept_verbatim():
    data = (FIX / "exhibit.txt").read_bytes()
    out = convert_document("exhibit.txt", data, **KW)
    assert out.ratio == 1.0
    assert out.markdown.split() == data.decode().split()
    bad = convert_document("x.txt", b"caf\xe9 bar", **KW)
    assert "�" in bad.markdown


def test_empty_refused():
    for name, data in (("a.htm", b"<html><body></body></html>"), ("a.txt", b"  \n ")):
        with pytest.raises(ConversionRefused) as e:
            convert_document(name, data, **KW)
        assert e.value.reason == "empty"


def test_markup_does_not_inflate_markdown_words():
    assert convert_mod.markdown_words("## Title\n\n| a | b |\n|---|---|\n| **x** | _y_ |\n\n> [link](http://u) z") == 7
