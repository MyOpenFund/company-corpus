"""Document bytes -> Markdown, with a word-ratio check against the source.

Word counting rule. Both sides are reduced to plain text, then run through the SAME final
step: the Markdown/literal marker characters ``| # * _ > ` ~`` are deleted (so a literal ``_``
or ``>`` in the source cancels against its escaped form in the Markdown), the text is split on
whitespace, and only tokens holding at least one letter or digit are counted (so ``-``, ``---``,
``+`` and ``______`` count on neither side).
- source: the visible text of ``<body>`` after the converter's own reduction
  (``live.documents._reduced_html``: hidden content, scripts, styles and ``ix:header`` removed;
  charset decoded as ``html_to_markdown`` does). Block elements break words, inline elements
  (``sup``, ``b``, ``a``, ``u``...) do not, as in the Markdown.
- Markdown: images dropped, ``[text](url)`` reduced to ``text``, raw HTML tags dropped,
  leading list markers (``1.``, ``-``, ``*``, ``+``) dropped, backslash escapes undone.
``ratio = markdown_words / source_words``. A ``.txt`` document is kept as text (ratio 1.0).
Known bias: a literal paragraph starting ``1. `` loses that token on the Markdown side only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import lxml.etree
import lxml.html

from ..live.documents import (
    _decode,
    _decode_checked,
    _reduced_html,
    html_to_markdown,
    unwrap_edgar_html,
)

_HTML_SUFFIXES = (".htm", ".html")
_INLINE = frozenset({"a", "abbr", "b", "big", "cite", "code", "del", "em", "font", "i", "ins", "label",
                     "mark", "q", "s", "small", "span", "strike", "strong", "sub", "sup", "tt", "u"})
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)\s]*(?:\([^)]*\)[^)\s]*)*(?:\s+\"[^\"]*\")?\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)\s]*(?:\([^)]*\)[^)\s]*)*(?:\s+\"[^\"]*\")?\)")
_TAG = re.compile(r"</?[A-Za-z][^<>]*>")
_LIST_MARKER = re.compile(r"^[ \t]*(?:\d+\.|[*+-])[ \t]+", re.MULTILINE)
_ESCAPE = re.compile(r"\\(.)")
_MARKERS = re.compile(r"[|#*_>`~]")


def _count(text: str) -> int:
    """The shared final step of both counts (see the module docstring)."""
    return sum(1 for t in _MARKERS.sub("", text).split() if any(c.isalnum() for c in t))


class ConversionRefused(ValueError):
    """A document that must not enter the corpus. ``reason`` is ``"too_large"``,
    ``"low_word_ratio"``, ``"replacement_chars"`` or ``"empty"``; ``ratio`` is the measured word
    ratio (None if unknown); ``replacement_chars`` the U+FFFD counted (``replacement_chars``
    only, else None); ``source_words`` the document's source words when they were counted
    (None for ``too_large``, never parsed; 0 for ``empty``)."""

    def __init__(self, reason: str, message: str = "", ratio: float | None = None,
                 replacement_chars: int | None = None, source_words: int | None = None):
        super().__init__(message or reason)
        self.reason = reason
        self.ratio = ratio
        self.replacement_chars = replacement_chars
        self.source_words = source_words


@dataclass(frozen=True)
class Converted:
    markdown: str
    source_words: int
    markdown_words: int
    ratio: float


def visible_words(html: bytes) -> int:
    """Words of the visible ``<body>`` text, after the converter's own reduction (hidden content
    and ``ix:header`` dropped, charset decoded as ``html_to_markdown`` does)."""
    text = _decode(html)
    if not text.strip():
        return 0
    try:
        reduced, marker, _ = _reduced_html(text)
    except lxml.etree.ParserError:
        return 0
    root = lxml.html.fromstring(reduced)
    body = root.find("body")
    body = body if body is not None else root
    out: list[str] = []
    for event, el in lxml.etree.iterwalk(body, events=("start", "end")):
        tag = el.tag if isinstance(el.tag, str) else None
        block = tag is not None and (tag not in _INLINE)
        if event == "start":
            out.append(" " if block else "")
            out.append(el.text or "" if tag else "")
        else:
            out.append(" " if block else "")
            if el is not body:
                out.append(el.tail or "")
    visible = "".join(out).replace("\xa0", " ")
    return _count(re.sub(re.escape(marker) + r"\d+" + re.escape(marker), "", visible))


def markdown_words(markdown: str) -> int:
    """Words of ``markdown`` once its markup is stripped (see the module docstring)."""
    text = _IMAGE.sub("", markdown)
    text = _LINK.sub(r"\1", text)
    text = _TAG.sub("", text)
    text = _LIST_MARKER.sub("", text)
    return _count(_ESCAPE.sub(r"\1", text))


#: :func:`looks_like_html` reads at most this many leading bytes.
HTML_SNIFF_BYTES = 2048
_HTML_START = re.compile(rb"<(?:!doctype\s+html|html|head|body)\b", re.IGNORECASE)


def looks_like_html(data: bytes, *, sniff_bytes: int = HTML_SNIFF_BYTES) -> bool:
    """True when the first non-blank characters within the first ``sniff_bytes`` bytes open an
    HTML document (``<!DOCTYPE html``, ``<html``, ``<head``, ``<body``; any case). Used for SGML
    documents, which carry no file name suffix to go by. Block tags (``<table>``, ``<p>``) are
    NOT openers: pre-2001 plain-text documents use ``<TABLE> <CAPTION> <S> <C>`` as layout
    markers, and the EX-27 financial data schedule opens with ``<TABLE> <S> <C>``."""
    head = data[:sniff_bytes].lstrip()
    return bool(head) and _HTML_START.match(head) is not None


_WRAPPER = re.compile(r"\A\s*<DOCUMENT>.*?<TEXT>[ \t]*\r?\n?(.*?)(?:</TEXT>.*)?\Z",
                      re.IGNORECASE | re.DOTALL)


def unwrap_edgar_document(text: str) -> str:
    """The body of a document that carries EDGAR's ``<DOCUMENT><TYPE>…<TEXT>`` wrapper (old
    per-document ``.txt`` files do), i.e. what lies between ``<TEXT>`` and ``</TEXT>``; any
    other text unchanged. :func:`unwrap_edgar_html` is its bytes twin, for ``.htm`` files."""
    m = _WRAPPER.match(text)
    return m.group(1) if m else text


#: A U+FFFD the HTML source writes itself, as a numeric reference (``&#65533;``, ``&#xFFFD;``,
#: any case, leading zeros, ``;`` optional as HTML allows). ASCII: found in the raw bytes of
#: any charset ``_decode`` reads (all ASCII-compatible).
_WRITTEN_FFFD = re.compile(rb"&#(?:0*65533(?![0-9])|[xX]0*[fF][fF][fF][dD](?![0-9a-fA-F]));?")
_PRIVATE_USE = range(0xE000, 0xF900)


def mark_written_replacements(html: bytes, *, literal: bool = True) -> tuple[bytes, str | None]:
    """The U+FFFD the HTML source writes itself replaced by a reference to a private-use
    character absent from the document (the returned marker; None when the source writes
    none): the conversion then makes U+FFFD only where WE lose a character, wherever the
    written ones stand (a comment, hidden content, an attribute are simply dropped), and the
    caller restores the marker to U+FFFD in the Markdown. Written means a numeric reference to
    U+FFFD, and, when ``literal`` and the document decodes strictly as UTF-8 (declared or not),
    a literal U+FFFD (``EF BF BD``); after the lossy windows-1252 fallback, or in a body the
    caller decoded (``literal=False``), a literal U+FFFD may be a loss and stays one."""
    refs = _WRITTEN_FFFD.search(html) is not None
    literal = literal and b"\xef\xbf\xbd" in html
    if not (refs or literal):
        return html, None
    text, codec = _decode_checked(html)
    lowered = text.lower()
    code = next(c for c in _PRIVATE_USE if chr(c) not in text
                and f"&#{c}" not in lowered and f"&#x{c:x}" not in lowered)
    ref = f"&#{code};".encode()
    out = _WRITTEN_FFFD.sub(ref, html)
    if literal and codec == "utf-8":
        out = out.replace(b"\xef\xbf\xbd", ref)
    return out, chr(code)


def _check_replacements(name: str, markdown: str, max_replacement_chars: int,
                        source_words: int) -> None:
    bad = markdown.count("\ufffd")
    if bad > max_replacement_chars:
        raise ConversionRefused("replacement_chars", f"{name}: {bad} undecodable characters "
                                f"(U+FFFD) > max_replacement_chars={max_replacement_chars}",
                                replacement_chars=bad, source_words=source_words)


def convert_document(name: str, data: bytes, *, max_html_bytes: int, min_word_ratio: float,
                     missing_words_tolerance: int, max_replacement_chars: int,
                     kind: str | None = None, text: str | None = None) -> Converted:
    """Convert one filing document. HTML goes through ``html_to_markdown``. Text is ``text``
    when the caller decoded it (the fetcher's charset rule), else ``data`` decoded as UTF-8 with
    replacement; its newlines are normalised to ``\\n``. For HTML, ``text`` is the decoded text
    ``data`` was encoded back from (an SGML part, a ``.txt`` body): its U+FFFD are counted too,
    since a charset that cannot hold U+FFFD (windows-1252) encodes them as ``?``. ``kind`` is ``"html"`` or ``"text"``;
    None decides by the suffix of ``name`` (``.htm``/``.html`` HTML, ``.txt`` text, any other
    raises ValueError).

    Raises :class:`ConversionRefused`: ``too_large`` (HTML over ``max_html_bytes``, never
    truncated), ``empty`` (no visible word), ``low_word_ratio`` (markdown words / source words
    under ``min_word_ratio`` AND more than ``missing_words_tolerance`` words missing: an
    absolute tolerance, so a 200-word exhibit is not refused for three words),
    ``replacement_chars`` (a Markdown, from text or HTML, with more than
    ``max_replacement_chars`` U+FFFD, which the word ratio cannot see: bytes that did not
    decode (for HTML, bytes neither the declared charset, UTF-8 nor windows-1252 decodes), or
    one the HTML parser makes (a NUL byte, ``&#0;``, an out-of-range or lone surrogate numeric
    reference)). For HTML, the U+FFFD the source writes itself are marked before the conversion
    and restored in its Markdown, never counted (:func:`mark_written_replacements`: references
    always, literal ones only after a strict UTF-8 decode of ``data``, never when the caller
    passed ``text``)."""
    lower = name.lower()
    if kind is None:
        if not lower.endswith(_HTML_SUFFIXES + (".txt",)):
            raise ValueError(f"{name}: only .htm, .html and .txt documents are converted")
        kind = "html" if lower.endswith(_HTML_SUFFIXES) else "text"
    if kind not in ("html", "text"):
        raise ValueError(f"{name}: kind must be 'html' or 'text', got {kind!r}")
    if kind == "html":
        if len(data) > max_html_bytes:
            raise ConversionRefused("too_large", f"{name}: {len(data)} bytes > max_html_bytes={max_html_bytes}")
        # A body decoded by the caller (``text``): its literal U+FFFD may be a loss, only the
        # references are the source's own. Both counts and the Markdown read the marked bytes.
        marked, marker = mark_written_replacements(data, literal=text is None)
        source = visible_words(marked)
        if source == 0:
            raise ConversionRefused("empty", f"{name}: no visible text", source_words=0)
        if text is not None:  # a lossy decode the bytes no longer show (U+FFFD encoded as "?")
            _check_replacements(name, text, max_replacement_chars, source)
        markdown = html_to_markdown(  # the cap was checked on ``data``; marking may add bytes
            marked, max_html_bytes=max_html_bytes + max(0, len(marked) - len(data)))
        _check_replacements(name, markdown, max_replacement_chars, source)
        if marker is not None:
            markdown = markdown.replace(marker, "\ufffd")
        words = markdown_words(markdown)
        ratio = words / source
        if ratio < min_word_ratio and source - words > missing_words_tolerance:
            raise ConversionRefused(
                "low_word_ratio", f"{name}: word ratio {ratio:.3f} < {min_word_ratio} and "
                f"{source - words} words missing > {missing_words_tolerance}", ratio,
                source_words=source)
        return Converted(markdown, source, words, ratio)
    markdown = data.decode("utf-8", errors="replace") if text is None else text
    markdown = markdown.replace("\r\n", "\n").replace("\r", "\n")
    words = len(markdown.split())
    _check_replacements(name, markdown, max_replacement_chars, words)
    if words == 0:
        raise ConversionRefused("empty", f"{name}: no text", source_words=0)
    return Converted(markdown, words, words, 1.0)
