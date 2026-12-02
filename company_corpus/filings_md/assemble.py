"""Assemble the converted documents of one filing into one Markdown and one sections sidecar.

Layout: the primary document's Markdown first, then each exhibit as ``# <TYPE> — <description>``
(``# <TYPE>`` when the description is empty), a blank line, and its Markdown. Exhibits are
separated from what precedes by a blank line, which belongs to the exhibit's section, so the
sections tile the Markdown exactly (no gap, no overlap).

The sidecar (schema 1) is the interface read by rag-engine: ``sections`` (``name``, ``kind``,
``start``, ``end``, ``source``) and ``title``. ``start`` and ``end`` are **Python string (code
point) offsets** into the Markdown, ``end`` exclusive; they are not byte offsets.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date

from .. import __version__
from ..live.documents import all_items_rules, find_sections
from .convert import Converted
from .index import SourceDoc

SCHEMA = 1


@dataclass(frozen=True)
class SectionSpan:
    name: str
    kind: str  # "item" | "exhibit" | "other"
    start: int
    end: int
    source: str  # SourceDoc.name


def filing_title(company: str, form: str, period_of_report: str | date | None,
                 filed: str | date) -> str:
    """The title of a filing, ISO dates: ``<company> <form> for the period ended <period>, filed
    <filed>`` (the MCP format), or ``<company> <form>, filed <filed>`` when the period is
    unknown (None or empty)."""
    if not period_of_report:
        return f"{company} {form}, filed {_iso(filed)}"
    return f"{company} {form} for the period ended {_iso(period_of_report)}, filed {_iso(filed)}"


def _iso(d: str | date) -> str:
    return d.isoformat() if isinstance(d, date) else d


def _primary_spans(md: str, form: str, source: str) -> list[SectionSpan]:
    items = find_sections(md, form, rules=all_items_rules(form))
    spans: list[SectionSpan] = []
    pos = 0

    def other(end: int) -> None:
        if end > pos:
            spans.append(SectionSpan("Other", "other", pos, end, source))

    for s in items:
        start = max(s.start, pos)
        other(start)
        pos = start
        if s.end > pos:
            spans.append(SectionSpan(s.name, "item", pos, s.end, source))
            pos = s.end
    other(len(md))
    return spans


def assemble_filing(docs: list[tuple[SourceDoc, Converted, bytes]], *, form: str, title: str,
                    min_word_ratio: float = 0.98) -> tuple[str, dict]:
    """``docs``: ``(source, converted, original bytes)``, the primary first, then the exhibits in
    filing order. Returns ``(markdown, sidecar)``. ``min_word_ratio`` is the conversion threshold
    the documents were checked against (recorded in the sidecar; not applied here)."""
    if not docs:
        raise ValueError("a filing needs at least its primary document")
    (primary, pconv, _), exhibits = docs[0], docs[1:]
    parts = [pconv.markdown]
    spans = _primary_spans(pconv.markdown, form, primary.name)
    length = len(pconv.markdown)
    seen: dict[str, int] = {}
    for doc, conv, _raw in exhibits:
        n = seen[doc.type] = seen.get(doc.type, 0) + 1
        name = doc.type if n == 1 else f"{doc.type}#{n}"
        heading = f"# {doc.type} — {doc.description}" if doc.description else f"# {doc.type}"
        text = f"\n\n{heading}\n\n{conv.markdown}" if length else f"{heading}\n\n{conv.markdown}"
        parts.append(text)
        spans.append(SectionSpan(name, "exhibit", length, length + len(text), doc.name))
        length += len(text)
    markdown = "".join(parts)
    sidecar = {
        "schema": SCHEMA, "title": title, "form": form,
        "sections": [{"name": s.name, "kind": s.kind, "start": s.start, "end": s.end,
                      "source": s.source} for s in spans],
        "sources": [{"name": d.name, "type": d.type, "description": d.description, "url": d.url,
                     "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
                    for d, _c, raw in docs],
        "conversion": {"package_version": __version__, "min_word_ratio": min_word_ratio,
                       "ratios": {d.name: c.ratio for d, c, _r in docs}},
    }
    return markdown, sidecar
