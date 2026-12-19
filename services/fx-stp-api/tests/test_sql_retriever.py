from decimal import Decimal

import pyodbc

from fx_stp_api.sql_retriever import fetch_desk_analytics, fetch_trade_facts
from rovo_shared.config import settings


def test_fetch_trade_facts_detects_ssi_mismatch_and_expired_bic() -> None:
    facts = fetch_trade_facts("TRD-2026-0076")
    assert facts is not None
    assert facts.trade.currency_pair == "USD/CHF"
    assert len(facts.breaks) == 1
    assert facts.breaks[0].break_class == "SSI mismatch"
    assert facts.breaks[0].error_code == "ERR_SSI_001"

    # Programmatic SWIFT MT300 diff catches the :57A: mismatch without any LLM
    assert facts.swift_diff.has_both_legs is True
    assert facts.swift_diff.tag_57a_match is False
    assert facts.swift_diff.inbound_57a_ssi_status == "expired_ssi_used"
    assert facts.swift_diff.tag_36_rate_match is True

    # Effective-dated reference joins & DuckDB execution logs populated
    assert any(s.effective_on_value_date for s in facts.ssi_records)
    assert len(facts.cutoff_rules) >= 1
    assert len(facts.fxdi_logs) >= 1

    # Provenance IDs ready for Gate 3 citation check
    cites = facts.citation_ids()
    assert "TRD-2026-0076" in cites
    assert facts.breaks[0].break_id in cites


def test_fetch_trade_facts_covers_all_five_break_classes_and_rate_diff() -> None:
    with pyodbc.connect(settings.mssql_conn_str, timeout=10) as conn:
        rows = conn.cursor().execute(
            """
            SELECT break_class, MIN(trade_id) AS sample_trade_id
            FROM dbo.stp_break_events
            GROUP BY break_class
            """
        ).fetchall()

    assert len(rows) == 5
    for row in rows:
        facts = fetch_trade_facts(row.sample_trade_id)
        assert facts is not None
        assert facts.breaks[0].break_class == row.break_class
        assert facts.swift_diff.has_both_legs is True

        if row.break_class == "confirmation mismatch":
            assert facts.swift_diff.tag_36_rate_match is False
            assert facts.swift_diff.rate_abs_diff is not None
            assert facts.swift_diff.rate_abs_diff > Decimal("0")


def test_fetch_trade_facts_missing_trade_returns_none() -> None:
    assert fetch_trade_facts("TRD-9999-9999") is None


def test_fetch_desk_analytics_from_duckdb_read_only() -> None:
    analytics = fetch_desk_analytics()
    assert analytics.total_trades == 100
    assert analytics.total_breaks == 25
    assert analytics.open_incidents == 10
    assert len(analytics.break_summary) == 5