import re
from typing import Literal

import pyodbc
from pydantic import BaseModel, ConfigDict

from rovo_shared.config import settings

# Ordered from most specific operational formats to generic long alphanumeric UTIs
REF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bTRD-\d{4}-\d{4}\b", re.IGNORECASE),
    re.compile(r"\b(?:AGL|BRK)-\d{4}-\d{4,6}\b", re.IGNORECASE),
    re.compile(r"\b(?:CPTY|ROVO)\d{6,14}\b", re.IGNORECASE),
    re.compile(r"\b(?=[A-Z0-9]{14,45}\b)(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]+\b", re.IGNORECASE),
)

RESOLVE_SQL = """
SELECT trade_id, 'CANONICAL' AS source_system, 'canonical' AS matched_via
FROM dbo.canonical_trades
WHERE trade_id = ?
UNION ALL
SELECT trade_id, source_system, 'crosswalk' AS matched_via
FROM dbo.trade_id_crosswalk
WHERE source_ref = ?
"""


class ResolutionResult(BaseModel):
    """Typed output of query-time entity resolution."""

    model_config = ConfigDict(extra="forbid")

    input_ref: str | None = None
    trade_id: str | None = None
    matched_via: Literal["canonical", "crosswalk", "not_found"] = "not_found"
    source_system: str | None = None


def extract_ref_candidates(text: str) -> list[str]:
    """Deterministically extracts normalized trade/message reference candidates from free text."""
    seen: set[str] = set()
    candidates: list[str] = []

    for pattern in REF_PATTERNS:
        for match in pattern.findall(text):
            token = match.strip().upper()
            if token not in seen:
                seen.add(token)
                candidates.append(token)

    return candidates


def resolve_trade_ref(ref: str) -> ResolutionResult:
    """Resolves a single canonical ID or upstream alias via parameterized SQL Server lookup."""
    normalized = ref.strip().upper()
    if not normalized:
        return ResolutionResult(input_ref=ref, matched_via="not_found")

    with pyodbc.connect(settings.mssql_conn_str, timeout=10) as conn:
        row = conn.cursor().execute(RESOLVE_SQL, (normalized, normalized)).fetchone()

    if row is None:
        return ResolutionResult(input_ref=normalized, matched_via="not_found")

    return ResolutionResult(
        input_ref=normalized,
        trade_id=row.trade_id,
        matched_via=row.matched_via,
        source_system=row.source_system,
    )


def resolve_from_query(query: str, explicit_ref: str | None = None) -> ResolutionResult:
    """Tries an explicit trade_ref first, then falls back to candidates extracted from the query."""
    candidates: list[str] = []
    if explicit_ref and explicit_ref.strip():
        candidates.append(explicit_ref.strip().upper())

    for cand in extract_ref_candidates(query):
        if cand not in candidates:
            candidates.append(cand)

    if not candidates:
        return ResolutionResult(matched_via="not_found")

    for cand in candidates:
        result = resolve_trade_ref(cand)
        if result.trade_id is not None:
            return result

    return ResolutionResult(input_ref=candidates[0], matched_via="not_found")