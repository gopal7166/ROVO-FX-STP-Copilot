import pyodbc

from fx_stp_api.resolver import (
    extract_ref_candidates,
    resolve_from_query,
    resolve_trade_ref,
)
from rovo_shared.config import settings


def test_extract_ref_candidates_from_free_text() -> None:
    assert extract_ref_candidates("Why did cpty30000076 fail?") == ["CPTY30000076"]
    assert extract_ref_candidates("Compare trd-2026-0076 and BRK-2026-0076") == [
        "TRD-2026-0076",
        "BRK-2026-0076",
    ]
    assert extract_ref_candidates("What is the escalation SLA for SSI mismatches?") == []


def test_resolve_canonical_and_all_crosswalk_aliases_live() -> None:
    # 1. Direct canonical trade_id lookup
    canonical = resolve_trade_ref("trd-2026-0076")
    assert canonical.trade_id == "TRD-2026-0076"
    assert canonical.matched_via == "canonical"
    assert canonical.source_system == "CANONICAL"

    # 2. Messy whitespace + lowercase upstream SWIFT_IN alias
    messy_alias = resolve_trade_ref("  cpty30000076 ")
    assert messy_alias.trade_id == "TRD-2026-0076"
    assert messy_alias.matched_via == "crosswalk"
    assert messy_alias.source_system == "SWIFT_IN"

    # 3. Dynamically verify every alias system stored for TRD-2026-0076 resolves back cleanly
    with pyodbc.connect(settings.mssql_conn_str, timeout=10) as conn:
        aliases = conn.cursor().execute(
            "SELECT source_system, source_ref FROM dbo.trade_id_crosswalk WHERE trade_id = ?",
            ("TRD-2026-0076",),
        ).fetchall()

    assert len(aliases) >= 4
    for row in aliases:
        resolved = resolve_trade_ref(row.source_ref)
        assert resolved.trade_id == "TRD-2026-0076"
        assert resolved.matched_via == "crosswalk"
        assert resolved.source_system == row.source_system


def test_resolve_unknown_and_sql_injection_payload_fail_safely() -> None:
    missing = resolve_trade_ref("TRD-9999-9999")
    assert missing.trade_id is None
    assert missing.matched_via == "not_found"

    sqli = resolve_trade_ref("' OR '1'='1")
    assert sqli.trade_id is None
    assert sqli.matched_via == "not_found"


def test_resolve_from_query_routing_cases() -> None:
    # Explicit ref takes priority even when query has no ID
    explicit = resolve_from_query("Check this SSI break", explicit_ref="CPTY30000076")
    assert explicit.trade_id == "TRD-2026-0076"

    # Free-text query extraction
    in_text = resolve_from_query("Investigate break on CPTY30000076 immediately")
    assert in_text.trade_id == "TRD-2026-0076"

    # General SOP question with no ID returns a clean miss (no crash)
    general = resolve_from_query("How do we handle a currency cutoff miss?")
    assert general.trade_id is None
    assert general.matched_via == "not_found"