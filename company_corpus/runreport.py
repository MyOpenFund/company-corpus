"""Structured run-reports + the exit-code doctrine.

One JSON line per run, appended atomically to data/runs.jsonl (ingested by the
vault). The report is machine-readable on purpose: per-source counters, capped
error samples and an explicit `truncated` flag — a discovery that stopped on a
fetch failure must never look like a completed listing.

Doctrine: a run that did no useful work must never exit 0.
  0 = clean (nothing-new counts as clean iff zero errors)
  1 = fatal
  3 = degraded = any truncation, OR zero useful work (zero new documents)
      while errors occurred (save errors and/or fetch errors) —
      recovered transient errors alongside actual new documents do NOT degrade.

A refusal the corpus made itself (the no-shrink guard, an identity collision)
is a failure of the RUN, not of any authority: it is counted by
`record_local_refusal` under `local_refusals` and in `totals.docs_failed`, with
no per-source row — see `source_codes.LOCAL_SOURCES`.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

_SAMPLE_CAP = 5
_SAMPLE_CHARS = 300
_FATAL_CHARS = 500


def clip(text: object, limit: int) -> str:
    """`text` when it fits in `limit` characters, else its first whole words and " …".

    Never the start of a word: an error often ends with the host, address or
    path it could not reach, and half of one is still a detail, but no longer
    one that a scan of the report can recognise. A text whose first word does
    not fit gives "…"."""
    text = str(text)
    if len(text) <= limit:
        return text
    words = re.match(r"(.*)[ \t\r\n]", text[:limit - 1], re.DOTALL)
    return f"{words.group(1).rstrip()} …".lstrip() if words else "…"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class SourceStats:
    source_code: str
    docs_seen: int = 0
    docs_new: int = 0
    docs_failed: int = 0
    fetch_errors: int = 0
    truncated: bool = False
    error_samples: list = field(default_factory=list)

    def record_fetch_error(self, msg: str, truncated: bool = False) -> None:
        self.fetch_errors += 1
        if truncated:
            self.truncated = True
        if len(self.error_samples) < _SAMPLE_CAP:
            self.error_samples.append(clip(msg, _SAMPLE_CHARS))

    def record_saved_counts(self, counts: dict) -> None:
        """Fold a storage.save_many-style {status: count} dict into the stats."""
        self.docs_new += counts.get("saved", 0)
        self.docs_failed += counts.get("error", 0)
        self.docs_seen += sum(counts.values())

    def to_dict(self) -> dict:
        return {
            "source_code": self.source_code,
            "docs_seen": self.docs_seen,
            "docs_new": self.docs_new,
            "docs_failed": self.docs_failed,
            "fetch_errors": self.fetch_errors,
            "truncated": self.truncated,
            "error_samples": list(self.error_samples),
        }


class RunReport:
    def __init__(self, tool: str, command: str):
        self.run_id = str(uuid.uuid4())
        self.tool = tool
        self.command = command
        self.started_at = _now()
        self.finished_at: str | None = None
        self.outcome: str | None = None
        self.exit_code: int | None = None
        self._sources: dict[str, SourceStats] = {}
        self._fatal: str | None = None
        self.local_refusals = 0
        self.details: dict | None = None
        self.local_refusal_samples: list = []

    def source(self, code: str) -> SourceStats:
        if code not in self._sources:
            self._sources[code] = SourceStats(code)
        return self._sources[code]

    def record_local_refusal(self, msg: str) -> None:
        """Count a refusal this corpus made itself, under no source row.

        The no-shrink guard and the identity checks refuse work locally: no
        backend failed, so no authority may carry the count (see
        ``source_codes.LOCAL_SOURCES`` -- a local refusal has no authority, and
        the registry holds only authorities). It still counts as a failure of
        the run: it folds into ``totals.docs_failed`` and therefore into the
        zero-useful-work rule, exactly like a source's ``docs_failed``.
        """
        self.local_refusals += 1
        if len(self.local_refusal_samples) < _SAMPLE_CAP:
            self.local_refusal_samples.append(clip(msg, _SAMPLE_CHARS))

    def finish(self, fatal: str | None = None) -> int:
        self.finished_at = _now()
        self._fatal = fatal
        srcs = self._sources.values()
        total_new = sum(s.docs_new for s in srcs)
        total_failed = sum(s.docs_failed for s in srcs) + self.local_refusals
        any_fetch_errors = any(s.fetch_errors for s in srcs)
        if fatal is not None:
            self.outcome, self.exit_code = "failed", 1
        elif (
            any(s.truncated for s in srcs)
            or (total_new == 0 and (total_failed > 0 or any_fetch_errors))
        ):
            self.outcome, self.exit_code = "degraded", 3
        else:
            self.outcome, self.exit_code = "ok", 0
        return self.exit_code

    def to_dict(self) -> dict:
        d = {
            "run_id": self.run_id,
            "tool": self.tool,
            "command": self.command,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "outcome": self.outcome,
            "exit_code": self.exit_code,
            "totals": {
                "docs_seen": sum(s.docs_seen for s in self._sources.values()),
                "docs_new": sum(s.docs_new for s in self._sources.values()),
                "docs_failed": (sum(s.docs_failed for s in self._sources.values())
                                + self.local_refusals),
            },
            "sources": [s.to_dict() for s in self._sources.values()],
        }
        if self.local_refusals:
            # Only when there are any: a key on every line of runs.jsonl would
            # be noise, and its absence reads as "the corpus refused nothing".
            d["local_refusals"] = {"count": self.local_refusals,
                                   "samples": list(self.local_refusal_samples)}
        if self.details:
            # Command-specific counters (e.g. store-batches per issuer); absent otherwise.
            d["details"] = self.details
        if self._fatal:
            d["fatal"] = clip(self._fatal, _FATAL_CHARS)
        return d

    def write(self, path: str) -> None:
        """Append the report as one line, atomically (single O_APPEND write)."""
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        line = (json.dumps(self.to_dict(), ensure_ascii=False) + "\n").encode()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
