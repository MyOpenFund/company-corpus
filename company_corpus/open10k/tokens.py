"""Token ids back to text, and the proof that the text is the published one.

The dataset stores each text as token ids of a byte-level BPE tokenizer. Decoding needs no
tokenizer library: each id stands for fixed bytes, and the joined bytes are the UTF-8 text.

The publisher's tokenizer normalises a text (Unicode NFKC) before cutting it, and publishes the
hash of the text before that. So the hash proves the decoding of a text that has nothing to
normalise; any other text comes back normalised (``5½`` as ``51⁄2``, a superscript ``¹`` as
``1``), and is flagged: figures must not be read from it.
"""
from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Sequence
from pathlib import Path


class DecodeError(ValueError):
    """``reason``: ``unknown_token``, ``not_utf8``, ``length_mismatch`` or ``hash_mismatch``."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _byte_of_symbol() -> dict[str, int]:
    """The byte-level alphabet: printable bytes write themselves, the others characters from
    U+0100 on."""
    keep = [*range(0x21, 0x7F), *range(0xA1, 0xAD), *range(0xAE, 0x100)]
    out = {chr(b): b for b in keep}
    rest = (b for b in range(256) if b not in set(keep))
    out.update({chr(0x100 + n): b for n, b in enumerate(rest)})
    return out


class TokenTable:
    def __init__(self, table: list[bytes | None]):
        self._table = table

    @classmethod
    def from_file(cls, path: Path, *, sha256: str | None = None) -> TokenTable:
        raw = Path(path).read_bytes()
        if sha256 is not None and hashlib.sha256(raw).hexdigest() != sha256:
            raise ValueError(f"{path}: not the pinned tokenizer (its sha256 differs)")
        spec = json.loads(raw)
        if (spec.get("decoder") or {}).get("type") != "ByteLevel":
            raise ValueError(f"{path}: not a ByteLevel tokenizer")
        vocab, added = spec["model"]["vocab"], spec.get("added_tokens") or []
        size = 1 + max([*vocab.values(), *(a["id"] for a in added)])
        symbols, table = _byte_of_symbol(), [None] * size
        for token, i in vocab.items():
            if all(c in symbols for c in token):  # else an added token listed here too
                table[i] = bytes(symbols[c] for c in token)
        for a in added:  # written as themselves, not in the byte alphabet
            table[a["id"]] = a["content"].encode("utf-8")
        return cls(table)

    def decode(self, ids: Sequence[int], *, n_tokens: int | None = None) -> str:
        if n_tokens is not None and len(ids) != n_tokens:
            raise DecodeError("length_mismatch", f"{len(ids)} tokens, {n_tokens} announced")
        if len(ids) and min(ids) < 0:  # a negative index would read the table from its end
            raise DecodeError("unknown_token", f"token id {min(ids)}")
        table = self._table
        try:
            raw = b"".join([table[i] for i in ids])
        except (IndexError, TypeError):
            bad = next(i for i in ids if i >= len(table) or table[i] is None)
            raise DecodeError("unknown_token", f"token id {bad} is not in the tokenizer") from None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DecodeError("not_utf8", str(exc)) from None


def check_text(text: str, *, text_sha256: str) -> bool:
    """True when ``text`` is exactly the published text, False when it is its normalised form.
    A difference normalisation cannot explain raises ``hash_mismatch``."""
    if hashlib.sha256(text.encode("utf-8")).hexdigest() == text_sha256:
        return True
    if not unicodedata.is_normalized("NFKC", text):
        raise DecodeError("hash_mismatch", "the text differs from the published hash, and "
                          "Unicode normalisation does not explain it")
    return False


def fraction_slashes(text: str) -> int:
    """How many ``⁄`` (U+2044) the text holds: in a normalised text, fractions such as ``½``,
    glued to the digits before them."""
    return text.count("\u2044")
