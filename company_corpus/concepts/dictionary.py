"""The concept dictionary (chantier 9 spec §6, chantier 10 spec §3).

``concepts.json`` defines each concept once: its meaning. ``tags/<table>.json`` says, for one
taxonomy, which filed tags answer each concept. A new taxonomy is a new tag table: no rule here
names an issuer, a country or a tag. Tags are identified by their full name ``ns:Tag``: the same
bare name in two namespaces is two tags. ``filed_before_period_end`` says, per concept (top-level
default, per-concept override), whether a fact filed before its period ended is dropped or kept.
"""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources

STATEMENTS = ("BS", "IS", "CF")
ON_SEVERAL = ("first", "sum")
#: How a ``first`` concept ranks its candidates for one period. ``statement_first`` (the default):
#: a value on the concept's statement, then on another statement, then elsewhere; then the latest
#: filing; then the chain order. ``chain_first``: the chain order before all that, for a concept
#: whose later tags are parts of the first one's figure (``sga_expense``: a G&A line on the face
#: must not beat the SG&A total filed in a note).
RANKS = ("statement_first", "chain_first")
STATUSES = ("reviewed", "not_reviewed")
KINDS = ("money", "money/shares", "shares")
#: Namespaces a table may take a tag from besides its own: cover-page facts
#: (shares_outstanding falls back to dei:EntityCommonStockSharesOutstanding).
HELPER_NAMESPACES: tuple[str, ...] = ("dei",)
#: Tag tables loaded when none are named, in order; a table is ``tags/<name>.json``.
DEFAULT_TABLES: tuple[str, ...] = ("us_gaap", "ifrs_full")
_SEMVER = re.compile(r"\d+\.\d+\.\d+")
#: What the selection does with a fact filed before its period ended (chantier 11): ``drop`` it
#: (a balance or a flow cannot be known before its period ends: such a fact is a wrong context or
#: a pro forma figure) or ``keep`` it (a declaration made ahead of its period is a real fact).
FILED_BEFORE_PERIOD_END = ("drop", "keep")
#: The keys a concept of ``concepts.json`` may carry: any other is refused, so a misspelt key
#: cannot silently fall back to a default.
CONCEPT_KEYS = ("label", "statement", "instant", "kind", "filed_before_period_end")
#: The same closed sets for the top level of ``concepts.json``, the top level of a tag table and
#: one entry of a tag table (``filed_before_period_end`` is a concept's meaning: never a table's).
CONCEPTS_FILE_KEYS = ("version", "conflict_tolerance", "restatement_tolerance",
                      "filed_before_period_end", "concepts")
TABLE_KEYS = ("taxonomy", "namespace", "position_version_prefix", "concepts")
ENTRY_KEYS = ("status", "on_several", "tags", "statement_only_tags", "computed", "rank", "fallback")
FALLBACK_KEYS = ("total_tag", "minus_tag", "frequencies", "check")
CHECK_KEYS = ("per_share_tag", "shares_tag", "plus_tag", "relative_tolerance", "per_share_tolerance",
              "max_rounding_share")
#: Duration bands a fallback may read (the selection's frequencies, ``instant`` excluded).
FALLBACK_FREQUENCIES = ("annual", "semiannual", "quarterly", "ytd9")


class DictionaryError(ValueError):
    """The dictionary files break their own rules."""


@dataclass(frozen=True)
class ComputedTotal:
    """``total_tag`` minus the first concept of ``minus_first_of`` minus the first tag of
    ``minus_first_tag_of``, all read on the balance sheet."""

    total_tag: str
    minus_first_of: tuple[str, ...]
    minus_first_tag_of: tuple[str, ...]


@dataclass(frozen=True)
class PerShareCheck:
    """The fallback's value must agree with ``per_share_tag`` x ``shares_tag`` (+ ``plus_tag``,
    0 when absent), all of the same filing: within the larger of ``relative_tolerance`` x |value|
    and ``per_share_tolerance`` x shares (the per-share figure's rounding). Two refusals make the
    check able to tell the answer: the total alone must FAIL it (else the check cannot tell a
    parent line filed under the total's tag from a consolidated one: Smithfield FY2009), and the
    rounding allowance ``per_share_tolerance`` x shares must not exceed ``max_rounding_share`` x
    |value| (a near-zero per-share figure admits anything: Great Lakes Dredge FY2012)."""

    per_share_tag: str
    shares_tag: str
    plus_tag: str | None
    relative_tolerance: float
    per_share_tolerance: float
    max_rounding_share: float


@dataclass(frozen=True)
class Fallback:
    """For a period the concept's chain leaves empty: ``total_tag`` minus ``minus_tag`` of one
    filing (both required), in ``frequencies`` only, accepted when ``check`` holds. The result is
    ``derived``, never a reported value. Its tags are read, not answered: they may be other
    concepts' chain tags."""

    total_tag: str
    minus_tag: str
    frequencies: tuple[str, ...]
    check: PerShareCheck

    @property
    def tags(self) -> tuple[tuple[str, str], ...]:
        """Every tag read, with the kind it is read as."""
        c = self.check
        out = [(self.total_tag, "money"), (self.minus_tag, "money"),
               (c.per_share_tag, "money/shares"), (c.shares_tag, "shares")]
        if c.plus_tag:
            out.append((c.plus_tag, "money"))
        return tuple(out)


@dataclass(frozen=True)
class ConceptDef:
    """What a concept means, whatever the taxonomy."""

    key: str
    label: str
    statement: str
    instant: bool
    kind: str             # money | money/shares | shares
    filed_before_period_end: str          # drop | keep


@dataclass(frozen=True)
class TagEntry:
    """How one taxonomy answers one concept."""

    concept: str
    status: str
    on_several: str
    tags: tuple[str, ...]                 # "ns:Tag", preference order
    statement_only_tags: tuple[str, ...]  # "ns:Tag", count only on the concept's statement
    computed: ComputedTotal | None = None
    rank: str = "statement_first"         # one of RANKS
    fallback: Fallback | None = None

    @property
    def all_tags(self) -> tuple[str, ...]:
        return (*self.tags, *self.statement_only_tags)


@dataclass(frozen=True)
class TagTable:
    name: str                     # file stem, e.g. "us_gaap"
    taxonomy: str
    namespace: str                # companyfacts namespace, e.g. "us-gaap"
    position_version_prefix: str  # how filing_statements.tag_version names this taxonomy
    entries: dict[str, TagEntry]  # concept key -> entry, in concepts.json order


@dataclass(frozen=True)
class TagSpec:
    """What a dictionary tag must look like to be ingested."""

    ns: str
    tag: str
    instant: bool
    kind: str
    taxonomy_ns: str              # namespace of the table the tag belongs to

    @property
    def full(self) -> str:
        return f"{self.ns}:{self.tag}"


@dataclass(frozen=True, eq=False)  # compared and cached by identity: one object per load
class Dictionary:
    version: str
    conflict_tolerance: float
    restatement_tolerance: float
    concepts: dict[str, ConceptDef]
    tables: tuple[TagTable, ...]

    @property
    def namespaces(self) -> tuple[str, ...]:
        """The taxonomy namespaces of the loaded tables, in table order."""
        return tuple(t.namespace for t in self.tables)

    def table(self, namespace: str) -> TagTable:
        for t in self.tables:
            if t.namespace == namespace:
                return t
        raise KeyError(namespace)

    def entries(self, key: str) -> list[tuple[TagTable, TagEntry]]:
        """The tables answering concept ``key``, in table order."""
        return [(t, t.entries[key]) for t in self.tables if key in t.entries]

    def tag_specs(self) -> dict[str, TagSpec]:
        """Every tag to ingest, chains and helpers alike, by full tag."""
        out: dict[str, TagSpec] = {}

        def add(full: str, instant: bool, kind: str, taxonomy_ns: str) -> None:
            ns, tag = full.split(":", 1)
            out[full] = TagSpec(ns, tag, instant, kind, taxonomy_ns)

        for t in self.tables:
            for e in t.entries.values():
                c = self.concepts[e.concept]
                for full in e.all_tags:
                    add(full, c.instant, c.kind, t.namespace)
                if e.computed:
                    for full in (e.computed.total_tag, *e.computed.minus_first_tag_of):
                        add(full, True, c.kind, t.namespace)
        for t in self.tables:  # after the chains: a fallback tag already ingested keeps its spec
            for e in t.entries.values():
                for full, kind in e.fallback.tags if e.fallback else ():
                    if full not in out:
                        add(full, False, kind, t.namespace)
        return out


def _full(tag: str, namespace: str) -> str:
    return tag if ":" in tag else f"{namespace}:{tag}"


def _tolerance(raw: dict, name: str) -> float:
    value = raw.get(name)
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        raise DictionaryError(f"{name} {value!r} must be a number >= 0")
    return float(value)


def _early_rule(value, where: str) -> str:
    if value not in FILED_BEFORE_PERIOD_END:
        raise DictionaryError(f"{where}: filed_before_period_end {value!r} must be one of "
                              f"{', '.join(FILED_BEFORE_PERIOD_END)}")
    return value


def _known_keys(raw: dict, allowed: Sequence[str], where: str) -> None:
    unknown = sorted(set(raw) - set(allowed))
    if unknown:
        raise DictionaryError(f"{where}: unknown key(s) {', '.join(unknown)}")


def _parse_concepts(raw: dict) -> dict[str, ConceptDef]:
    _known_keys(raw, CONCEPTS_FILE_KEYS, "concepts.json")
    default = _early_rule(raw.get("filed_before_period_end"), "concepts.json")
    out: dict[str, ConceptDef] = {}
    for key, c in (raw.get("concepts") or {}).items():
        _known_keys(c, CONCEPT_KEYS, f"concepts: {key}")
        if c.get("statement") not in STATEMENTS:
            raise DictionaryError(f"concepts: {key}: unknown statement {c.get('statement')!r}")
        if not isinstance(c.get("instant"), bool):
            raise DictionaryError(f"concepts: {key}: instant must be true or false")
        if c.get("kind") not in KINDS:
            raise DictionaryError(f"concepts: {key}: kind {c.get('kind')!r} is invalid")
        early = _early_rule(c.get("filed_before_period_end", default), f"concepts: {key}")
        out[key] = ConceptDef(key, c.get("label") or key, c["statement"], c["instant"], c["kind"],
                              early)
    return out


def _parse_fallback(raw, where: str, namespace: str, concept: ConceptDef,
                    own: tuple[str, ...]) -> Fallback:
    if not isinstance(raw, dict):
        raise DictionaryError(f"{where}: fallback must be an object")
    _known_keys(raw, FALLBACK_KEYS, f"{where}: fallback")
    if concept.kind != "money" or concept.instant:
        raise DictionaryError(f"{where}: a fallback needs a money concept read over a duration")
    check = raw.get("check")
    if not isinstance(check, dict):
        raise DictionaryError(f"{where}: fallback: check is required")
    _known_keys(check, CHECK_KEYS, f"{where}: fallback: check")
    frequencies = tuple(raw.get("frequencies") or ())
    if not frequencies or any(f not in FALLBACK_FREQUENCIES for f in frequencies):
        raise DictionaryError(f"{where}: fallback: frequencies {list(frequencies)!r} must be among "
                              f"{', '.join(FALLBACK_FREQUENCIES)}")
    for key in ("total_tag", "minus_tag"):
        if not raw.get(key):
            raise DictionaryError(f"{where}: fallback: {key} is required")
    for key in ("per_share_tag", "shares_tag"):
        if not check.get(key):
            raise DictionaryError(f"{where}: fallback: check: {key} is required")
    fb = Fallback(_full(raw["total_tag"], namespace), _full(raw["minus_tag"], namespace),
                  frequencies,
                  PerShareCheck(_full(check["per_share_tag"], namespace),
                                _full(check["shares_tag"], namespace),
                                _full(check["plus_tag"], namespace) if check.get("plus_tag") else None,
                                _tolerance(check, "relative_tolerance"),
                                _tolerance(check, "per_share_tolerance"),
                                _tolerance(check, "max_rounding_share")))
    for full, _ in fb.tags:
        if full in own:
            raise DictionaryError(f"{where}: fallback tag {full} is in its own chain")
        if full.split(":", 1)[0] != namespace:
            raise DictionaryError(f"{where}: fallback tag {full} is outside namespace {namespace}")
    return fb


def _parse_table(name: str, raw: dict, concepts: dict[str, ConceptDef],
                 seen: dict[str, str]) -> TagTable:
    _known_keys(raw, TABLE_KEYS, name)
    namespace = raw.get("namespace") or ""
    prefix = raw.get("position_version_prefix") or ""
    if not namespace:
        raise DictionaryError(f"{name}: namespace is required")
    if not isinstance(prefix, str) or not prefix:
        raise DictionaryError(f"{name}: position_version_prefix is required")
    allowed = {namespace, *HELPER_NAMESPACES}
    entries: dict[str, TagEntry] = {}
    raw_entries = raw.get("concepts") or {}
    for key in raw_entries:
        if key not in concepts:
            raise DictionaryError(f"{name}: unknown concept {key}")
    for key in concepts:                  # concepts.json order
        if key not in raw_entries:
            continue
        e = raw_entries[key]
        where = f"{name}: {key}"
        _known_keys(e, ENTRY_KEYS, where)
        if e.get("on_several") not in ON_SEVERAL:
            raise DictionaryError(f"{where}: on_several {e.get('on_several')!r} is invalid")
        if e.get("status") not in STATUSES:
            raise DictionaryError(f"{where}: status {e.get('status')!r} is invalid")
        rank = e.get("rank", "statement_first")
        if rank not in RANKS:
            raise DictionaryError(f"{where}: rank {rank!r} is invalid")
        if rank != "statement_first" and e["on_several"] != "first":
            raise DictionaryError(f"{where}: rank {rank} needs on_several first")
        tags = tuple(_full(t, namespace) for t in e.get("tags") or ())
        only = tuple(_full(t, namespace) for t in e.get("statement_only_tags") or ())
        if not tags and not only:
            raise DictionaryError(f"{where}: no tags")
        computed = None
        if "computed" in e:
            m = e["computed"]
            computed = ComputedTotal(_full(m["total_tag"], namespace), tuple(m["minus_first_of"]),
                                     tuple(_full(t, namespace) for t in m["minus_first_tag_of"]))
            for ref in computed.minus_first_of:
                if ref not in concepts:
                    raise DictionaryError(f"{where}: computed refers to unknown concept {ref}")
        helpers = (computed.total_tag, *computed.minus_first_tag_of) if computed else ()
        for full in (*tags, *only, *helpers):
            ns = full.split(":", 1)[0]
            if full in seen:
                raise DictionaryError(f"{where}: tag {full} already in {seen[full]}")
            if ns not in allowed:
                raise DictionaryError(f"{where}: tag {full} is outside namespace {namespace}")
            seen[full] = where
        fallback = (_parse_fallback(e["fallback"], where, namespace, concepts[key], (*tags, *only))
                    if "fallback" in e else None)
        if fallback and e["on_several"] != "first":
            raise DictionaryError(f"{where}: a fallback needs on_several first")
        if fallback and computed:
            raise DictionaryError(f"{where}: an entry has a computed total or a fallback, not both")
        entries[key] = TagEntry(key, e["status"], e["on_several"], tags, only, computed, rank,
                                fallback)
    return TagTable(name, raw.get("taxonomy") or namespace, namespace, prefix, entries)


def parse_dictionary(concepts_raw: dict, tables_raw: Sequence[tuple[str, dict]]) -> Dictionary:
    """Validate and build; every refusal names the file and the concept at fault."""
    version = concepts_raw.get("version", "")
    if not _SEMVER.fullmatch(version):
        raise DictionaryError(f"version {version!r} is not MAJOR.MINOR.PATCH")
    conflict = _tolerance(concepts_raw, "conflict_tolerance")
    restatement = _tolerance(concepts_raw, "restatement_tolerance")
    concepts = _parse_concepts(concepts_raw)
    seen: dict[str, str] = {}
    tables: list[TagTable] = []
    for name, raw in tables_raw:
        for other in tables:          # before the tags, so the error names the real overlap
            if other.namespace == raw.get("namespace"):
                raise DictionaryError(f"{name}: namespace {other.namespace} already in {other.name}")
            if other.position_version_prefix == raw.get("position_version_prefix"):
                raise DictionaryError(f"{name}: position_version_prefix "
                                      f"{other.position_version_prefix} already in {other.name}")
        tables.append(_parse_table(name, raw, concepts, seen))
    return Dictionary(version, conflict, restatement, concepts, tuple(tables))


_LOADED: dict[tuple[str, ...], Dictionary] = {}


def load_dictionary(tables: Sequence[str] = DEFAULT_TABLES) -> Dictionary:
    """The packaged concepts and the named tag tables, parsed once per table list."""
    if isinstance(tables, str):
        raise TypeError("tables is a sequence of table names, not a string")
    key = tuple(tables)
    if key not in _LOADED:
        root = resources.files(__package__)
        concepts = json.loads(root.joinpath("concepts.json").read_text(encoding="utf-8"))
        raws = [(name, json.loads(root.joinpath("tags", f"{name}.json").read_text(encoding="utf-8")))
                for name in key]
        _LOADED[key] = parse_dictionary(concepts, raws)
    return _LOADED[key]
