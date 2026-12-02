"""Document bytes -> Markdown, with a word-ratio check against the source.

Word counting rule (both sides use ``str.split()`` on plain text):
- source words: the visible text of the HTML *after* the same reduction the converter sees
  (``live.documents._reduced_html``: hidden content, scripts, styles and ``ix:header`` removed; the ``<title>`` is not rendered either),
  decoded with the converter's own charset rules; anchor markers are removed;
- Markdown words: table pipes, table separator rows, ``#`` ``*`` ``_`` ``>`` markers and link
  syntax (``[text](url)`` keeps ``text``, drops ``url``) are stripped first, so markup never
  inflates the count.
``ratio = markdown_words / source_words``. A ``.txt`` document is kept as text (ratio 1.0).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import lxml.etree
import lxml.html

from ..live.documents import _decode, _reduced_html, html_to_markdown

_HTML_SUFFIXES = (".htm", ".html")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_SEPARATOR = re.compile(r"^[\s|:\-]+$", re.MULTILINE)
_MARKERS = re.compile(r"[|#*_>]")


class ConversionRefused(ValueError):
    """A document that must not enter the corpus. ``reason`` is ``"too_large"``,
    ``"low_word_ratio"`` or ``"empty"``; ``ratio`` is the measured word ratio (None if unknown)."""

    def __init__(self, reason: str, message: str = "", ratio: float | None = None):
        super().__init__(message or reason)
        self.reason = reason
        self.ratio = ratio


@dataclass(frozen=True)
class Converted:
    markdown: str
    source_words: int
    markdown_words: int
    ratio: float


def visible_words(html: bytes) -> int:
    """Words of the visible text, after the converter's own reduction (hidden content and
    ``ix:header`` dropped, charset decoded as ``html_to_markdown`` does)."""
    text = _decode(html)
    if not text.strip():
        return 0
    try:
        reduced, marker, _ = _reduced_html(text)
    except lxml.etree.ParserError:
        return 0
    root = lxml.html.fromstring(reduced)
    for title in root.xpath("//title"):  # the converter does not render the document title
        title.drop_tree()
    visible = " ".join(root.itertext()).replace("\xa0", " ")
    return len(re.sub(re.escape(marker) + r"\d+" + re.escape(marker), "", visible).split())


def markdown_words(markdown: str) -> int:
    """Words of ``markdown`` once its markup is stripped (see the module docstring)."""
    text = _LINK.sub(r"\1", markdown)
    text = _SEPARATOR.sub("", text)
    return len(_MARKERS.sub(" ", text).split())


def convert_document(name: str, data: bytes, *, max_html_bytes: int,
                     min_word_ratio: float) -> Converted:
    """Convert one filing document. HTML (``.htm``/``.html``) goes through ``html_to_markdown``;
    anything else is text, decoded UTF-8 (``errors="replace"``). Raises :class:`ConversionRefused`:
    ``too_large`` (HTML over ``max_html_bytes``, never truncated), ``empty`` (no visible word),
    ``low_word_ratio`` (markdown words / source words under ``min_word_ratio``)."""
    if name.lower().endswith(_HTML_SUFFIXES):
        if len(data) > max_html_bytes:
            raise ConversionRefused("too_large", f"{name}: {len(data)} bytes > max_html_bytes={max_html_bytes}")
        source = visible_words(data)
        if source == 0:
            raise ConversionRefused("empty", f"{name}: no visible text")
        markdown = html_to_markdown(data, max_html_bytes=max_html_bytes)
        words = markdown_words(markdown)
        ratio = words / source
        if ratio < min_word_ratio:
            raise ConversionRefused("low_word_ratio", f"{name}: word ratio {ratio:.3f} < {min_word_ratio}", ratio)
        return Converted(markdown, source, words, ratio)
    markdown = data.decode("utf-8", errors="replace")
    words = len(markdown.split())
    if words == 0:
        raise ConversionRefused("empty", f"{name}: no text")
    return Converted(markdown, words, words, 1.0)
