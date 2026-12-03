import re
from pathlib import Path

import pytest

import company_corpus.filings_md.convert as convert_mod
from company_corpus.filings_md import ConversionRefused, convert_document, visible_words
from company_corpus.filings_md.convert import looks_like_html, unwrap_edgar_document, unwrap_edgar_html

FIX = Path(__file__).parent.parent / "fixtures" / "filings_md"
KW = dict(max_html_bytes=20_000_000, min_word_ratio=0.98, missing_words_tolerance=0,
          max_replacement_chars=0)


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
    bad = convert_document("x.txt", b"caf\xe9 bar", **{**KW, "max_replacement_chars": 1})
    assert "\ufffd" in bad.markdown  # undecodable bytes are visible, and refused by default


def test_empty_refused():
    for name, data in (("a.htm", b"<html><body></body></html>"), ("a.txt", b"  \n ")):
        with pytest.raises(ConversionRefused) as e:
            convert_document(name, data, **KW)
        assert e.value.reason == "empty"


def test_markup_does_not_inflate_markdown_words():
    assert convert_mod.markdown_words("## Title\n\n| a | b |\n|---|---|\n| **x** | _y_ |\n\n> [link](http://u) z") == 7


def _ratio(body: str) -> float:
    html = f"<html><head><title>T title</title></head><body>{body}</body></html>".encode()
    return convert_document("p.htm", html, max_html_bytes=20_000_000, min_word_ratio=0.0,
                            missing_words_tolerance=0, max_replacement_chars=0).ratio


@pytest.mark.parametrize("body", [
    "<p>see snake_case and ______ here</p>",
    "<ol><li>first</li><li>second</li></ol><ul><li>a<ul><li>b<ul><li>c</li></ul></li></ul></li></ul>",
    '<p>logo <img src="x.png" alt="Acme company logo"> then <a href="http://e.com/a_(b)">li</a>nk and <u>un</u>derlined</p>',
    "<p>Revenue<sup>1</sup> rose and costs<sup>(2)</sup> fell</p>",
    "<table><tr><th>A</th><th>B</th></tr><tr><td>-</td><td>&gt; 5</td></tr></table>",
])
def test_counts_are_symmetric(body):
    assert _ratio(body) == pytest.approx(1.0)


def test_title_not_counted_body_only():
    assert visible_words(b"<html><head><title>a b c</title></head><body><p>one</p></body></html>") == 1


def test_suffix_rules():
    ok = dict(max_html_bytes=1000, min_word_ratio=0.0, missing_words_tolerance=0,
              max_replacement_chars=0)
    assert convert_document("A.HTM", b"<p>hi there</p>", **ok).source_words == 2
    assert convert_document("A.TXT", b"hi there", **ok).ratio == 1.0
    with pytest.raises(ValueError):
        convert_document("a.pdf", b"%PDF hi there", **ok)


def test_kind_overrides_the_suffix():
    html = b"<html><body><p>alpha beta gamma</p></body></html>"
    as_html = convert_document("doc1.txt", html, kind="html", **KW)
    assert "<html" not in as_html.markdown.lower() and "alpha beta gamma" in as_html.markdown
    as_text = convert_document("doc1.htm", b"plain words here", kind="text", **KW)
    assert as_text.markdown == "plain words here"
    with pytest.raises(ValueError, match="kind"):
        convert_document("a.htm", html, kind="pdf", **KW)


@pytest.mark.parametrize("body,expected", [
    (b"  \n<HTML><BODY>x</BODY></HTML>", True), (b"<!DOCTYPE html><html>", True),
    (b"<body>", True), (b"<HEAD><TITLE>x</TITLE>", True),
    # Pre-2001 plain-text layout markers, never HTML openers (EX-27: <TABLE> <S> <C>).
    (b"<TABLE> <S> <C>\n<TOTAL-ASSETS> 5", False), (b"<p>x</p>", False), (b"<div>x</div>", False),
    (b"<HTMLX>", False), (b"Plain text <html> later", False), (b"<ARTICLE> 5", False), (b"", False),
    (b" " * 3000 + b"<html>", False),
])
def test_looks_like_html(body, expected):
    assert looks_like_html(body) is expected


def _lossy(monkeypatch, keep):
    def cut(html, *, max_html_bytes):
        return " ".join(["word"] * keep)
    monkeypatch.setattr(convert_mod, "html_to_markdown", cut)


def test_missing_words_tolerance_both_ways(monkeypatch):
    html = ("<html><body><p>" + " ".join(["word"] * 40) + "</p></body></html>").encode()
    _lossy(monkeypatch, 37)  # ratio 0.925, 3 words missing
    kw = {**KW, "missing_words_tolerance": 20}
    out = convert_document("a.htm", html, **kw)
    assert out.markdown_words == 37 and out.ratio < 0.98
    with pytest.raises(ConversionRefused) as e:
        convert_document("a.htm", html, **{**KW, "missing_words_tolerance": 2})
    assert e.value.reason == "low_word_ratio"
    _lossy(monkeypatch, 10)  # 30 missing: over the tolerance
    with pytest.raises(ConversionRefused):
        convert_document("a.htm", html, **kw)


def test_replacement_characters_refused_over_the_threshold():
    with pytest.raises(ConversionRefused) as e:
        convert_document("a.txt", b"x", text="caf\ufffd au lait", **KW)
    assert e.value.reason == "replacement_chars"
    out = convert_document("a.txt", b"x", text="caf\ufffd au lait",
                           **{**KW, "max_replacement_chars": 1})
    assert out.markdown == "caf\ufffd au lait"
    with pytest.raises(ConversionRefused):  # undecodable bytes with no text given
        convert_document("a.txt", b"caf\xe9 au lait", **KW)


def test_text_newlines_normalised():
    out = convert_document("a.txt", b"one\r\ntwo\rthree\n", **KW)
    assert out.markdown == "one\ntwo\nthree\n"


def test_unwrap_edgar_document():
    wrapped = ("<DOCUMENT>\n<TYPE>EX-27\n<SEQUENCE>3\n<FILENAME>a.txt\n<TEXT>\n"
               "<HTML><BODY>x</BODY></HTML>\n</TEXT>\n</DOCUMENT>\n")
    assert unwrap_edgar_document(wrapped).strip() == "<HTML><BODY>x</BODY></HTML>"
    assert unwrap_edgar_document("plain <TEXT> text") == "plain <TEXT> text"


# ---- follow-up: U+FFFD on the HTML path ----

def _html(body: bytes, meta: bytes = b"") -> bytes:
    return b"<html><head>" + meta + b"</head><body><p>" + body + b"</p></body></html>"


def test_html_with_undecodable_bytes_is_refused():
    # declared UTF-8, and bytes no charset rule decodes (0x81, 0x8D: undefined in cp1252)
    data = _html(b"Exhibit caf\x81 cr\x8dme words of the agreement.", b"<meta charset=utf-8>")
    with pytest.raises(ConversionRefused) as e:
        convert_document("x.htm", data, **KW)
    assert e.value.reason == "replacement_chars" and "2" in str(e.value)
    out = convert_document("x.htm", data, **{**KW, "max_replacement_chars": 2})
    assert out.markdown.count("\ufffd") == 2


def test_html_declared_utf8_holding_latin1_is_decoded_not_refused():
    # the declared charset fails, so the HTML rule falls back to windows-1252: no U+FFFD
    data = _html(b"Exhibit caf\xe9 cr\xe8me words.", b"<meta charset=utf-8>")
    assert "café crème" in convert_document("x.htm", data, **KW).markdown


def test_html_with_a_literal_replacement_character_is_the_source_s_own():
    # Since 0.6.1 a U+FFFD the source writes (here literal, in a strict UTF-8 decode) is not a
    # loss of ours: it is not counted (see test_a_replacement_character_written_by_the_source…).
    data = _html("Exhibit \ufffd words.".encode())
    assert convert_document("x.htm", data, **KW).markdown.count("\ufffd") == 1


def test_modern_html_fixture_is_not_refused_for_replacement_chars():
    out = convert_document("primary_small.htm", _small(), **KW)
    assert "\ufffd" not in out.markdown


# ---- fix round 1: EDGAR's per-document wrapper on .htm files ----

_WRAPPER_LINES = ("EX-31.1", "10", "a10-kexhibit31109282024.htm", "Document")


def test_unwrap_edgar_html_bytes_on_a_real_wrapped_exhibit():
    data = (FIX / "ex31_wrapped.htm").read_bytes()
    body = unwrap_edgar_html(data)
    assert body.startswith(b"<html>") and body.rstrip().endswith(b"</html>")
    assert b"<TYPE>" not in body and b"</TEXT>" not in body
    assert data.find(body) > 0  # a byte slice: no decode, the body's own <meta charset> holds


def test_unwrap_edgar_html_bytes_leaves_other_bytes_unchanged():
    plain = b"<html><body><p>plain <TEXT> words</p></body></html>"
    assert unwrap_edgar_html(plain) is plain
    latin = b"<DOCUMENT>\r\n<TYPE>EX-4\r\n<TEXT>\r\n<p>caf\xe9</p>\r\n</TEXT>\r\n</DOCUMENT>\r\n"
    assert unwrap_edgar_html(latin) == b"<p>caf\xe9</p>\r\n"


def test_wrapped_exhibit_converted_from_its_body_has_no_wrapper_lines():
    body = unwrap_edgar_html((FIX / "ex31_wrapped.htm").read_bytes())
    md = convert_document("a10-kexhibit31109282024.htm", body, **KW).markdown
    assert md.lstrip().startswith("Exhibit 31.1")
    lines = {line.strip() for line in md.splitlines()}
    assert not lines & set(_WRAPPER_LINES)


def test_html_from_a_lossy_decode_is_refused_on_its_decoded_text():
    # the decoded text held U+FFFD that the part's charset (windows-1252) turned into "?"
    data = b"<html><body><p>Exhibit caf? words of the agreement.</p></body></html>"
    text = "<html><body><p>Exhibit caf� words of the agreement.</p></body></html>"
    with pytest.raises(ConversionRefused) as e:
        convert_document("doc1.txt", data, kind="html", text=text, **KW)
    assert e.value.reason == "replacement_chars"
    assert convert_document("doc1.txt", data, kind="html", text=text.replace("�", "e"), **KW)


_XML_INCOMPATIBLE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def test_xml_incompatible_control_characters_are_mapped_before_the_tree_is_edited():
    # Real excerpts (SLB EX-10.11, TJX EX-10.55): Word's optional hyphen U+001F and
    # non-breaking hyphen U+001E as numeric references, inside <font> wrappers the reduction
    # unwraps (lxml refused to set such text: "All strings must be XML compatible").
    # Adversarial tail: raw U+000B/U+000C/U+001E/U+001F, U+FFFE, and a link target whose text
    # starts with a control character (the anchor marker is prepended to it).
    out = convert_document("control_chars.htm", (FIX / "control_chars.htm").read_bytes(), **KW)
    assert not _XML_INCOMPATIBLE.search(out.markdown)
    assert "exchanged by declaration" in out.markdown  # optional hyphen: dropped
    assert "take-or-pay contract" in out.markdown and "non-financial" in out.markdown
    assert "e-mail or by fax." in out.markdown  # U+000C is HTML whitespace
    assert "Section 2. Notices" in out.markdown  # U+000B: a Word line break
    assert out.ratio == 1.0


def test_nul_in_text_is_still_an_undecodable_character():
    html = b"<html><body><p>alpha\x00beta gamma</p></body></html>"
    with pytest.raises(ConversionRefused) as e:
        convert_document("nul.htm", html, **KW)
    assert e.value.reason == "replacement_chars"


def test_nul_and_controls_inside_attributes_do_not_break_the_conversion():
    html = (b'<html><body><p><a href="#t\x00a\x1fg">see the notes</a></p>'
            b'<p id="t\x00a\x1fg" title="x\x01y"><span>Notes</span> to the statements.</p>'
            b'<p><a href="https://example.com/a\x1fb" title="&#1;">link text</a></p></body></html>')
    out = convert_document("attr.htm", html, **KW)
    assert "Notes to the statements." in out.markdown and "link text" in out.markdown
    assert not _XML_INCOMPATIBLE.search(out.markdown)
    assert out.ratio == 1.0


@pytest.mark.parametrize("tag", [
    "<a hr\x01ef='x'>", "<a data-x\x0b='1'>", "<p \x01>", "<a href=x \x1f>", "<p a\ufffeb='1'>"])
def test_attribute_names_with_xml_incompatible_characters_are_dropped(tag):
    # lxml refuses to edit an element whose attribute NAME holds such a character; the
    # attribute is dropped (a name is never kept text), the element and its words are kept.
    html = f"<html><body><p>before</p>{tag}alpha beta</{tag[1]}><p>after</p></body></html>"
    out = convert_document("attr_name.htm", html.encode(), **KW)
    assert "alpha beta" in out.markdown and "after" in out.markdown
    assert not _XML_INCOMPATIBLE.search(out.markdown)
    assert out.ratio == 1.0


def test_c1_heavy_exhibit_converts():
    # C1 controls are XML compatible: kept as decoded (UTF-8 U+0080-U+009F, or windows-1252
    # punctuation for single bytes); five cp1252 holes become U+FFFD and refuse, as before.
    c1 = "".join(f"<p><span>word{i} \u0085 \u0096 next{i}</span></p>" for i in range(200))
    out = convert_document("c1.htm", f"<html><body>{c1}</body></html>".encode(), **KW)
    assert out.ratio == 1.0 and "word199" in out.markdown
    single = b"<html><body><p><span>don\x92t \x93quoted\x94 \x96 dash</span></p></body></html>"
    assert "don’t" in convert_document("cp.htm", single, **KW).markdown


def test_blank_separator_elements_keep_their_word_break():
    # MarkItDown (markdownify) drops a whitespace-only <b>/<i>/<sup> and a blank <div>/<p>
    # with its whitespace, joining the words around it ("AMENDMENTNO.3TO", "changesin"):
    # real excerpts of three exhibits refused at 0.975-0.979 and of General Mills' 10-K (0.64).
    out = convert_document("blank_separators.htm",
                           (FIX / "blank_separators.htm").read_bytes(), **KW)
    for phrase in ("**AMENDMENT** **NO.** **3** **TO**", "*State* *Antitakeover* *Statute*",
                   "R.L. (Luxembourg) owns", "war, and changes in governmental agricultural"):
        assert phrase in out.markdown
    assert out.ratio == 1.0


@pytest.mark.parametrize("html, expected", [
    ("<p>A<i> </i>B</p>", "A B"), ("<p>A<sup>&#160;</sup>B</p>", "A B"),
    ("<p>A<a href='#x'> </a>B</p>", "A B"), ("<div>A<p>&#160;</p>B</div>", "A B"),
    ("<div>A<div></div>B</div>", "A B"), ("<div>A<div><b> </b></div>B</div>", "A B"),
    ("<p>A<b></b>B</p>", "AB"),  # an empty inline element breaks no word, in a browser either
    # markdownify keeps only a plain space at an inline element's edge (Equifax EX-21:
    # "Ltd.<sup>&#160;(4)</sup>"); any other edge whitespace becomes one.
    ("<p>Ltd.<sup>&#160;(4)</sup></p>", "Ltd. (4)"), ("<p>A<b>\nB\t</b>C</p>", "A **B** C"),
    ("<p>A<i>&#160;<u>B</u>&#160;</i>C</p>", "A *<u>B</u>* C"),
])
def test_blank_elements_become_a_space(html, expected):
    md = convert_document("x.htm", f"<html><body>{html}</body></html>".encode(),
                          **KW).markdown
    assert " ".join(md.split()) == expected


def test_refusal_carries_the_source_words_when_counted():
    html = b"<html><body><p>one two &#0; three</p></body></html>"
    with pytest.raises(ConversionRefused) as e:
        convert_document("r.htm", html, **KW)
    assert e.value.source_words == 3  # a lone U+FFFD is no word (no alphanumeric character)
    with pytest.raises(ConversionRefused) as e:
        convert_document("r.txt", "a b �".encode(), **KW)
    assert e.value.source_words == 3
    with pytest.raises(ConversionRefused) as e:
        convert_document("e.htm", b"<html><body> </body></html>", **KW)
    assert e.value.source_words == 0
    with pytest.raises(ConversionRefused) as e:
        convert_document("big.htm", b"x" * 10, **{**KW, "max_html_bytes": 5})
    assert e.value.source_words is None


def test_surrogate_pair_references_are_combined_before_the_parse():
    # Real cut (PPL EX-4): math letters written as UTF-16 surrogate pairs in numeric references,
    # which the parser turned into two U+FFFD each (792 in the exhibit). Adversarial tail: a hex
    # pair in mixed case, and lone or reversed surrogates, which stay U+FFFD and are counted.
    data = (FIX / "surrogate_pairs.htm").read_bytes()
    out = convert_document("surrogate_pairs.htm", data, **{**KW, "max_replacement_chars": 4})
    assert "\U0001d43c" in out.markdown and "Hex pair \U0001d43c then decimal pair \U0001d43c" \
        in out.markdown
    assert out.markdown.count("�") == 4
    assert out.ratio == 1.0
    with pytest.raises(ConversionRefused) as e:
        convert_document("surrogate_pairs.htm", data, **KW)
    assert e.value.replacement_chars == 4
    assert "\U0001d43c" in convert_mod.html_to_markdown(data)  # the live path too


@pytest.mark.parametrize("written", [b"&#65533;", b"&#xFFFD;", b"&#xfffd;", b"&#0065533;",
                                     "�".encode()])
def test_a_replacement_character_written_by_the_source_is_not_a_decoding_loss(written):
    # Real case (Pulte EX-10, an OCR'd signature line): "PULTEGROUP, INC. &#65533;.-By:".
    html = (b'<html><head><meta charset="utf-8"></head><body><p>PULTEGROUP, INC. ' + written
            + b'.-By: Name: D. Bryce Langen</p></body></html>')
    out = convert_document("ex10.htm", html, **KW)
    assert out.markdown.count("�") == 1 and out.ratio == 1.0


@pytest.mark.parametrize("lost", [b"\x00", b"&#0;", b"&#55349;"])
def test_a_replacement_character_made_by_the_parse_is_still_counted(lost):
    html = (b'<html><body><p>PULTEGROUP, INC. &#65533; signed ' + lost + b' here</p></body></html>')
    with pytest.raises(ConversionRefused) as e:
        convert_document("ex10.htm", html, **KW)
    assert e.value.reason == "replacement_chars" and e.value.replacement_chars == 1


def test_a_literal_replacement_character_after_a_lossy_decode_is_still_counted():
    # Not UTF-8 (0x81 is undefined in windows-1252 too): every U+FFFD may be a loss.
    html = b"<html><body><p>caf\xe9 \x81 and " + "�".encode() + b" here</p></body></html>"
    with pytest.raises(ConversionRefused) as e:
        convert_document("x.htm", html, **KW)
    assert e.value.reason == "replacement_chars"


# ---- fix wave 2: a written U+FFFD is marked, not subtracted ----

_W = " ".join(f"w{i}" for i in range(300))


@pytest.mark.parametrize("html", [
    # a U+FFFD written where the conversion drops it must not cancel one we made in the text
    f"<html><body><!-- &#65533; --><p>{_W} bad\x00char</p></body></html>",
    f"<html><body><div style='display:none'>&#65533;</div><p>{_W} bad&#0;char</p></body></html>",
    f"<html><head><script>var a='&#65533;';</script></head><body><p>{_W} bad&#55349;char</p>"
    "</body></html>",
    f"<html><body><p title='&#xFFFD;'>{_W} bad\x00char</p></body></html>",
    f"<html><head><title>&#65533;</title></head><body><p>{_W} bad\x00char</p></body></html>",
    f"<html><body><ix:header>��</ix:header><p>{_W} bad\x00char</p></body></html>",
    f"<html><body><p>{_W} <a href='http://x/?a=&#65533;'>link</a> bad\x00char</p></body></html>",
    f"<html><body><p>{_W} sig&#65533;line bad\x00char</p></body></html>",
])
def test_a_written_replacement_character_never_hides_one_we_made(html):
    with pytest.raises(ConversionRefused) as e:
        convert_document("x.htm", html.encode(), **KW)
    assert e.value.reason == "replacement_chars" and e.value.replacement_chars == 1


@pytest.mark.parametrize("written", ["&#65533;", "&#XfffD;", "&#65533 ", "�"])
def test_a_visible_written_replacement_character_is_kept_in_the_markdown(written):
    out = convert_document("x.htm", f"<html><body><p>{_W} sig{written}line</p></body></html>"
                           .encode(), **KW)
    assert out.markdown.count("�") == 1 and out.ratio == 1.0


def test_a_written_replacement_character_is_marked_in_any_declared_charset():
    html = ('<html><head><meta charset="windows-1252"></head><body><p>caf\xe9 sig&#65533;line'
            '</p></body></html>').encode("cp1252")
    out = convert_document("x.htm", html, **KW)
    assert "café" in out.markdown and out.markdown.count("�") == 1


def test_the_marker_never_collides_with_the_source():
    # The source holds the first private-use characters, as characters and as references.
    html = ("<html><body><p>a  b &#57345; c &#xE002; d &#65533; e</p></body></html>")
    out = convert_document("x.htm", html.encode(), **KW)
    assert out.markdown.count("�") == 1
    assert "" in out.markdown and "" in out.markdown and "" in out.markdown
