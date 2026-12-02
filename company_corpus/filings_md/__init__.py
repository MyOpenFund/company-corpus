"""Lean 10-K acquisition: EDGAR filing -> text documents -> Markdown + sections sidecar."""
from .index import (
    EXCLUDED_NAME_PATTERNS, EXCLUDED_TYPE_PATTERNS, FilingIndexError, SourceDoc, needs_complete_submission,
    parse_index_page, sgml_documents, text_documents)

__all__ = ["EXCLUDED_NAME_PATTERNS", "EXCLUDED_TYPE_PATTERNS",
           "FilingIndexError", "SourceDoc", "needs_complete_submission",
           "parse_index_page", "sgml_documents", "text_documents"]
