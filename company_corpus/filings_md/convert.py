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
#: any case, leading zeros, ``;`` optional as HTML allows).
_WRITTEN_FFFD = re.compile(r"&#(?:0*65533(?![0-9])|[xX]0*[fF][fF][fF][dD](?![0-9a-fA-F]))")


def written_replacement_chars(html: bytes, *, literal: bool = True) -> int:
    """U+FFFD the HTML source writes explicitly, which are not a loss of ours: numeric references
    to U+FFFD, plus, when ``literal`` and the bytes decode losslessly (a declared charset or
    UTF-8, strictly), the literal U+FFFD characters (UTF-8 ``EF BF BD``). After a lossy decode
    (the windows-1252 fallback) a literal U+FFFD may be a loss, so none is subtracted. Known
    limit: a reference inside content the conversion drops (hidden, ``<script>``) is subtracted
    too."""
    text, lossless = _decode_checked(html)
    written = len(_WRITTEN_FFFD.findall(text))
    if literal and lossless:
        written += text.count("\ufffd")
    return written


def _check_replacements(name: str, markdown: str, max_replacement_chars: int,
                        source_words: int, written: int = 0) -> None:
    """Refuses when the U+FFFD of ``markdown``, less the ``written`` ones the source holds
    explicitly (:func:`written_replacement_chars`), exceed ``max_replacement_chars``."""
    bad = markdown.count("\ufffd") - written
    if bad > max_replacement_chars:
        note = f"; {written} written by the source not counted" if written else ""
        raise ConversionRefused("replacement_chars", f"{name}: {bad} undecodable characters "
                                f"(U+FFFD) > max_replacement_chars={max_replacement_chars}{note}",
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
    reference)). For HTML, the U+FFFD the source writes itself are not counted
    (:func:`written_replacement_chars`: references always, literal ones only after a strict
    decode of ``data``, never when the caller passed ``text``)."""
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
        source = visible_words(data)
        if source == 0:
            raise ConversionRefused("empty", f"{name}: no visible text", source_words=0)
        if text is not None:  # a lossy decode the bytes no longer show (U+FFFD encoded as "?")
            _check_replacements(name, text, max_replacement_chars, source)
        markdown = html_to_markdown(data, max_html_bytes=max_html_bytes)
        # A body decoded by the caller (``text``): its literal U+FFFD may be a loss, only the
        # references are the source's own.
        written = written_replacement_chars(data, literal=text is None)
        _check_replacements(name, markdown, max_replacement_chars, source, written)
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
