from __future__ import annotations

import hashlib
import json
import unicodedata

import pytest

from company_corpus.open10k.tokens import DecodeError, TokenTable, check_text, fraction_slashes

from .conftest import ids_of, tokenizer_json


@pytest.fixture
def table(tmp_path):
    path = tmp_path / "tokenizer.json"
    path.write_text(json.dumps(tokenizer_json()), encoding="utf-8")
    return TokenTable.from_file(path)


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def test_every_character_comes_back(table):
    text = "".join(chr(c) for c in range(0, 0x250)) + "\r\n| a | b |\n\t€ ’ 漢字 \U0001d43c"
    assert table.decode(ids_of(text)) == text


def test_merged_and_added_tokens(table):
    assert table.decode([256, 301, 257, 258, 302, 300]) == "Item    the of\n\n\n<|start|>"


@pytest.mark.parametrize("ids", [[-1], [65, 259], [65, 303], [10**9]])
def test_an_id_outside_the_table_is_refused(table, ids):
    with pytest.raises(DecodeError) as e:
        table.decode(ids)
    assert e.value.reason == "unknown_token"


def test_bytes_that_are_not_utf8_are_refused(table):
    with pytest.raises(DecodeError) as e:
        table.decode(ids_of("€")[:2])
    assert e.value.reason == "not_utf8"


def test_length_is_checked(table):
    with pytest.raises(DecodeError) as e:
        table.decode([65, 66], n_tokens=3)
    assert e.value.reason == "length_mismatch"


def test_exact_text():
    assert check_text("a\r\nb", text_sha256=sha("a\r\nb")) is True


def test_normalised_text_is_accepted_and_flagged():
    original = "Rate 5½ %™"
    decoded = unicodedata.normalize("NFKC", original)
    assert check_text(decoded, text_sha256=sha(original)) is False
    assert fraction_slashes(decoded) == 1


def test_a_difference_normalisation_cannot_explain_is_refused():
    with pytest.raises(DecodeError) as e:
        check_text("Rate 5½", text_sha256=sha("another text"))
    assert e.value.reason == "hash_mismatch"


def test_another_tokenizer_is_refused(tmp_path):
    path = tmp_path / "tokenizer.json"
    path.write_text(json.dumps(tokenizer_json()), encoding="utf-8")
    with pytest.raises(ValueError, match="sha256"):
        TokenTable.from_file(path, sha256="0" * 64)


def test_a_tokenizer_of_another_kind_is_refused(tmp_path):
    path = tmp_path / "tokenizer.json"
    path.write_text(json.dumps({**tokenizer_json(), "decoder": {"type": "WordPiece"}}))
    with pytest.raises(ValueError, match="ByteLevel"):
        TokenTable.from_file(path)
