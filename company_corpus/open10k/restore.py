"""The original text back from its normalised form, proven by the published hash.

The dataset's tokenizer normalised each text (Unicode NFKC) and publishes the SHA-256 of the text
before that. Most differences come from a few characters, whose inverse can be guessed: the empty
box of the cover page (``¨``), a non-breaking hyphen, ``™``, ``½``. A guess is returned only when
its hash is the published one, so a wrong one cannot get in.
"""
from __future__ import annotations

import hashlib
import heapq
import re
import unicodedata
from collections.abc import Callable, Iterator
from typing import NamedTuple

_Rule = Callable[[str], str]


class Text(NamedTuple):
    """A document's text. ``exact``: its hash is the published one. ``restored``: it is so after
    :func:`restore_text`; None when it is not exact and no search was made."""
    text: str
    exact: bool
    restored: bool | None


def _nfkc(c: str) -> str:
    return unicodedata.normalize("NFKC", c)


def _each(characters: str) -> _Rule:
    """Every normalised form of ``characters`` back to its character, the longest form first."""
    back = {_nfkc(c): c for c in characters}
    pattern = re.compile("|".join(re.escape(k) for k in sorted(back, key=len, reverse=True)))
    return lambda text: pattern.sub(lambda m: back[m.group()], text)


def _swap(old: str, new: str) -> _Rule:
    return lambda text: text.replace(old, new)


def _where(pattern: str, new: str) -> _Rule:
    # The patterns start with their literal and look behind after it: the engine then jumps from
    # one occurrence to the next. A look-behind first is tried at every character, 100 times slower.
    compiled = re.compile(pattern)
    return lambda text: compiled.sub(new, text)


#: Words that end in TM and are no trade mark: ATM, HTM, LTM...
_ACRONYMS = "".join(rf"(?<!\b{w}TM)" for w in
                    ("A", "D", "F", "G", "GA", "H", "L", "M", "O", "R", "S", "T"))
_AFTER_A_NAME = r"(?<=[^\W_]TM|[).®”\"]TM)"
_FRACTIONS = "¼½¾" + "".join(map(chr, range(0x2150, 0x215F)))

#: One entry per kind of character. The readings of an entry exclude each other, the likeliest
#: first (measured on 566 annual reports, 1993 to 2026).
_RULES: tuple[tuple[_Rule, ...], ...] = (
    (_each("¨´¯¸˘˙˚˛˜˝"),),
    (_swap("\u2010", "\u2011"),),
    (_each(_FRACTIONS),),
    (_where(r"TM(?![A-Za-z])" + _AFTER_A_NAME + _ACRONYMS, "™"),
     _where(r"TM(?![A-Za-z])" + _ACRONYMS, "™"),
     _where(r"TM(?!EN|[a-z])" + _AFTER_A_NAME + _ACRONYMS, "™"),
     _swap("TM", "™")),
    (_where(r"SM(?![A-Za-z])(?<=[a-z0-9)]SM)", "℠"), _where(r"SM(?!\w)(?<=\wSM)", "℠")),
    (_where(r"\.\.\.(?!\.)(?<!\....)", "…"), _swap("...", "…")),
    (_swap("μ", "µ"),),
)


def _candidates(text: str) -> Iterator[str]:
    """Every rule that changes something, by its first reading; then the choices nearest to that
    one (another reading, or the rule left out, which comes last)."""
    options: list[list[_Rule | None]] = []
    for readings in _RULES:
        seen, choices = {text}, []
        for rule in readings:
            changed = rule(text)
            if changed not in seen:
                seen.add(changed)
                choices.append(rule)
        if choices:
            options.append([*choices, None])
    first = (0,) * len(options)
    heap, queued = [(0, first)], {first}
    while heap:
        _, choice = heapq.heappop(heap)
        candidate = text
        for rules, n in zip(options, choice):
            rule = rules[n]
            if rule is not None:
                candidate = rule(candidate)
        yield candidate
        for k, n in enumerate(choice):
            if n + 1 < len(options[k]):
                following = (*choice[:k], n + 1, *choice[k + 1:])
                if following not in queued:
                    queued.add(following)
                    heapq.heappush(heap, (sum(following), following))


def restore_text(text: str, *, text_sha256: str, max_tries: int) -> str | None:
    """The text whose hash is ``text_sha256`` and whose normalised form is ``text``, or None when
    no guess among the first ``max_tries`` is it."""
    if max_tries < 1:
        return None
    for n, candidate in enumerate(_candidates(text), start=1):
        if hashlib.sha256(candidate.encode("utf-8")).hexdigest() == text_sha256:
            return candidate
        if n >= max_tries:
            return None
    return None
