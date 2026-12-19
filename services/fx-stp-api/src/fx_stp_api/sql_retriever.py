from datetime import date, datetime, time
from decimal import Decimal
from typing import Literal

import duckdb
import pyodbc
from pydantic import BaseModel, ConfigDict, Field

from rovo_shared.config import settings


def _iso(val: date | datetime | time | str | None) -> str | None:
    if val is None:
        return None
    return val.isoformat() if hasattr(val, "isoformat") else str(val)


def _strip(val: str | None) -> str | None:
    return val.strip() if isinstance(val, str) else val


class TradeRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trade_id: str
    external_agile_id: str
    uti: str
    swift_ref_20: str | None
    common_ref_22c: str | None
    currency_pair: str
    buy_ccy: str
    sell_ccy: str
    notional_buy: Decimal
    notional_sell: Decimal
    execution_rate: Decimal
    product_type: str
    counterparty_lei: str
    counterparty_name: str
    counterparty_bic: str
    trade_timestamp_utc: str
    value_date: str
    stp_status: str


class BreakEventRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    break_id: str
    source_system: str
    error_code: str
    break_class: str
    severity: str
    error_message: str
    detected_at_utc: str
    resolved_at_utc: str | None
    raw_log_gcs_uri: str | None


class SwiftMessageRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    msg_id: str
    msg_type: str
    direction: str
    sender_bic: str
    receiver_bic: str
    tag_20_ref: str
    tag_22c_common_ref: str
    tag_57a_account_with: str
    tag_36_rate: Decimal
    match_status: str
    raw_payload: str
    gcs_uri: str | None
    received_at_utc: str


class SsiRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ssi_id: str
    currency: str
    correspondent_bic: str
    beneficiary_account: str
    settlement_method: str
    version_num: int
    effective_from: str
    effective_to: str | None
    is_active: bool
    effective_on_value_date: bool


class CutoffRuleRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str
    currency: str
    market_calendar: str
    cutoff_time_utc: str
    holiday_date: str | None
    holiday_name: str | None
    hits_value_date_holiday: bool


class FxdiLogRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    log_id: str
    stage: str
    level: str
    message: str
    logged_at_utc: str


class SwiftDiff(BaseModel):
    """Deterministic Python comparison of outbound vs. inbound MT300 fields."""

    model_config = ConfigDict(extra="forbid")

    has_both_legs: bool
    outbound_57a: str | None = None
    inbound_57a: str | None = None
    tag_57a_match: bool | None = None
    inbound_57a_ssi_status: Literal["active_match", "expired_ssi_used", "unknown_bic", "unavailable"] = "unavailable"
    outbound_36_rate: Decimal | None = None
    inbound_36_rate: Decimal | None = None
    tag_36_rate_match: bool | None = None
    rate_abs_diff: Decimal | None = None


class TradeFacts(BaseModel):
    """Complete deterministic ground-truth packet for one resolved trade."""

    model_config = ConfigDict(extra="forbid")

    trade: TradeRecord
    breaks: list[BreakEventRecord] = Field(default_factory=list)
    swift_messages: list[SwiftMessageRecord] = Field(default_factory=list)
    swift_diff: SwiftDiff
    ssi_records: list[SsiRecord] = Field(default_factory=list)
    cutoff_rules: list[CutoffRuleRecord] = Field(default_factory=list)
    fxdi_logs: list[FxdiLogRecord] = Field(default_factory=list)

    def citation_ids(self) -> set[str]:
        """Authoritative SQL/log IDs passed into Gate 3 for deterministic citation verification."""
        ids: set[str] = {self.trade.trade_id}
        ids.update(b.break_id for b in self.breaks)
        ids.update(m.msg_id for m in self.swift_messages)
        ids.update(s.ssi_id for s in self.ssi_records)
        ids.update(c.rule_id for c in self.cutoff_rules)
        ids.update(log.log_id for log in self.fxdi_logs)
        return ids


class BreakSummaryRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    break_class: str
    severity: str
    break_count: int


class DeskAnalytics(BaseModel):
    """OLAP desk-wide summary served from DuckDB in read-only mode."""

    model_config = ConfigDict(extra="forbid")

    total_trades: int
    total_breaks: int
    open_incidents: int
    break_summary: list[BreakSummaryRow] = Field(default_factory=list)


def _compute_swift_diff(
    messages: list[SwiftMessageRecord],
    ssi_records: list[SsiRecord],
) -> SwiftDiff:
    outbound = next((m for m in messages if m.direction == "OUTBOUND"), None)
    inbound = next((m for m in messages if m.direction == "INBOUND"), None)

    if outbound is None or inbound is None:
        return SwiftDiff(has_both_legs=False)

    tag_57a_match = outbound.tag_57a_account_with == inbound.tag_57a_account_with
    rate_diff = abs(outbound.tag_36_rate - inbound.tag_36_rate)
    rate_match = rate_diff == Decimal("0")

    effective_bics = {s.correspondent_bic for s in ssi_records if s.effective_on_value_date}
    expired_bics = {s.correspondent_bic for s in ssi_records if not s.effective_on_value_date}

    if inbound.tag_57a_account_with in effective_bics:
        ssi_status: Literal["active_match", "expired_ssi_used", "unknown_bic", "unavailable"] = "active_match"
    elif inbound.tag_57a_account_with in expired_bics:
        ssi_status = "expired_ssi_used"
    else:
        ssi_status = "unknown_bic"

    return SwiftDiff(
        has_both_legs=True,
        outbound_57a=outbound.tag_57a_account_with,
        inbound_57a=inbound.tag_57a_account_with,
        tag_57a_match=tag_57a_match,
        inbound_57a_ssi_status=ssi_status,
        outbound_36_rate=outbound.tag_36_rate,
        inbound_36_rate=inbound.tag_36_rate,
        tag_36_rate_match=rate_match,
        rate_abs_diff=rate_diff,
    )


def _fetch_fxdi_logs(trade_id: str) -> list[FxdiLogRecord]:
    db_path = settings.resolved_duckdb_path
    if not db_path.exists():
        return []

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = con.execute(
            """
            SELECT log_id, stage, level, message, logged_at_utc
            FROM fxdi_logs
            WHERE trade_id = ?
            ORDER BY logged_at_utc ASC
            """,
            [trade_id],
        ).fetchall()
    finally:
        con.close()

    return [
        FxdiLogRecord(
            log_id=r[0],
            stage=r[1],
            level=r[2],
            message=r[3],
            logged_at_utc=_iso(r[4]) or "",
        )
        for r in rows
    ]


def fetch_trade_facts(trade_id: str) -> TradeFacts | None:
    """Fetches canonical trade state, breaks, MT300s, effective-dated SSIs, cutoffs, and FXDI logs."""
    normalized_id = trade_id.strip().upper()
    if not normalized_id:
        return None

    with pyodbc.connect(settings.mssql_conn_str, timeout=10) as conn:
        cur = conn.cursor()

        t_row = cur.execute(
            """
            SELECT trade_id, external_agile_id, uti, swift_ref_20, common_ref_22c,
                   currency_pair, buy_ccy, sell_ccy, notional_buy, notional_sell,
                   execution_rate, product_type, counterparty_lei, counterparty_name,
                   counterparty_bic, trade_timestamp_utc, value_date, stp_status
            FROM dbo.canonical_trades
            WHERE trade_id = ?
            """,
            (normalized_id,),
        ).fetchone()

        if t_row is None:
            return None

        trade = TradeRecord(
            trade_id=_strip(t_row.trade_id) or "",
            external_agile_id=_strip(t_row.external_agile_id) or "",
            uti=_strip(t_row.uti) or "",
            swift_ref_20=_strip(t_row.swift_ref_20),
            common_ref_22c=_strip(t_row.common_ref_22c),
            currency_pair=_strip(t_row.currency_pair) or "",
            buy_ccy=_strip(t_row.buy_ccy) or "",
            sell_ccy=_strip(t_row.sell_ccy) or "",
            notional_buy=Decimal(str(t_row.notional_buy)),
            notional_sell=Decimal(str(t_row.notional_sell)),
            execution_rate=Decimal(str(t_row.execution_rate)),
            product_type=_strip(t_row.product_type) or "",
            counterparty_lei=_strip(t_row.counterparty_lei) or "",
            counterparty_name=_strip(t_row.counterparty_name) or "",
            counterparty_bic=_strip(t_row.counterparty_bic) or "",
            trade_timestamp_utc=_iso(t_row.trade_timestamp_utc) or "",
            value_date=_iso(t_row.value_date) or "",
            stp_status=_strip(t_row.stp_status) or "",
        )

        break_rows = cur.execute(
            """
            SELECT break_id, source_system, error_code, break_class, severity,
                   error_message, detected_at_utc, resolved_at_utc, raw_log_gcs_uri
            FROM dbo.stp_break_events
            WHERE trade_id = ?
            ORDER BY detected_at_utc ASC
            """,
            (normalized_id,),
        ).fetchall()

        breaks = [
            BreakEventRecord(
                break_id=_strip(b.break_id) or "",
                source_system=_strip(b.source_system) or "",
                error_code=_strip(b.error_code) or "",
                break_class=_strip(b.break_class) or "",
                severity=_strip(b.severity) or "",
                error_message=b.error_message,
                detected_at_utc=_iso(b.detected_at_utc) or "",
                resolved_at_utc=_iso(b.resolved_at_utc),
                raw_log_gcs_uri=b.raw_log_gcs_uri,
            )
            for b in break_rows
        ]

        swift_rows = cur.execute(
            """
            SELECT msg_id, msg_type, direction, sender_bic, receiver_bic,
                   tag_20_ref, tag_22c_common_ref, tag_57a_account_with, tag_36_rate,
                   match_status, raw_payload, gcs_uri, received_at_utc
            FROM dbo.swift_messages
            WHERE trade_id = ?
            ORDER BY received_at_utc ASC
            """,
            (normalized_id,),
        ).fetchall()

        swift_messages = [
            SwiftMessageRecord(
                msg_id=_strip(m.msg_id) or "",
                msg_type=_strip(m.msg_type) or "",
                direction=_strip(m.direction) or "",
                sender_bic=_strip(m.sender_bic) or "",
                receiver_bic=_strip(m.receiver_bic) or "",
                tag_20_ref=_strip(m.tag_20_ref) or "",
                tag_22c_common_ref=_strip(m.tag_22c_common_ref) or "",
                tag_57a_account_with=_strip(m.tag_57a_account_with) or "",
                tag_36_rate=Decimal(str(m.tag_36_rate)),
                match_status=_strip(m.match_status) or "",
                raw_payload=m.raw_payload,
                gcs_uri=m.gcs_uri,
                received_at_utc=_iso(m.received_at_utc) or "",
            )
            for m in swift_rows
        ]

        # Effective-dated SSI join: fetch all versions for counterparty + legs, flagging active AS OF value_date
        ssi_rows = cur.execute(
            """
            SELECT ssi_id, currency, correspondent_bic, beneficiary_account,
                   settlement_method, version_num, effective_from, effective_to, is_active,
                   CASE
                       WHEN effective_from <= ? AND (effective_to IS NULL OR effective_to >= ?)
                       THEN 1 ELSE 0
                   END AS effective_on_value_date
            FROM dbo.ssi_reference_versioned
            WHERE counterparty_lei = ? AND currency IN (?, ?)
            ORDER BY currency ASC, version_num DESC
            """,
            (t_row.value_date, t_row.value_date, trade.counterparty_lei, trade.buy_ccy, trade.sell_ccy),
        ).fetchall()

        ssi_records = [
            SsiRecord(
                ssi_id=_strip(s.ssi_id) or "",
                currency=_strip(s.currency) or "",
                correspondent_bic=_strip(s.correspondent_bic) or "",
                beneficiary_account=_strip(s.beneficiary_account) or "",
                settlement_method=_strip(s.settlement_method) or "",
                version_num=int(s.version_num),
                effective_from=_iso(s.effective_from) or "",
                effective_to=_iso(s.effective_to),
                is_active=bool(s.is_active),
                effective_on_value_date=bool(s.effective_on_value_date),
            )
            for s in ssi_rows
        ]

        # Effective-dated currency cutoff & holiday rules AS OF value_date
        cutoff_rows = cur.execute(
            """
            SELECT rule_id, currency, market_calendar, cutoff_time_utc,
                   holiday_date, holiday_name,
                   CASE WHEN holiday_date = ? THEN 1 ELSE 0 END AS hits_value_date_holiday
            FROM dbo.currency_cutoffs_holidays
            WHERE currency IN (?, ?)
              AND effective_from <= ?
              AND (effective_to IS NULL OR effective_to >= ?)
            ORDER BY currency ASC, rule_id ASC
            """,
            (t_row.value_date, trade.buy_ccy, trade.sell_ccy, t_row.value_date, t_row.value_date),
        ).fetchall()

        cutoff_rules = [
            CutoffRuleRecord(
                    rule_id=_strip(c.rule_id) or "",
                    currency=_strip(c.currency) or "",
                    market_calendar=_strip(c.market_calendar) or "",
                    cutoff_time_utc=_iso(c.cutoff_time_utc) or "",
                    holiday_date=_iso(c.holiday_date),
                    holiday_name=_strip(c.holiday_name),
                    hits_value_date_holiday=bool(c.hits_value_date_holiday),
            )
            for c in cutoff_rows
        ]

    fxdi_logs = _fetch_fxdi_logs(normalized_id)
    swift_diff = _compute_swift_diff(swift_messages, ssi_records)

    return TradeFacts(
        trade=trade,
        breaks=breaks,
        swift_messages=swift_messages,
        swift_diff=swift_diff,
        ssi_records=ssi_records,
        cutoff_rules=cutoff_rules,
        fxdi_logs=fxdi_logs,
    )


def fetch_desk_analytics() -> DeskAnalytics:
    """Queries DuckDB OLAP mirror in read-only mode for desk-wide break metrics."""
    con = duckdb.connect(str(settings.resolved_duckdb_path), read_only=True)
    try:
        total_trades = con.execute("SELECT COUNT(*) FROM canonical_trades").fetchone()[0]
        total_breaks = con.execute("SELECT COUNT(*) FROM stp_break_events").fetchone()[0]
        open_incidents = con.execute(
            "SELECT COUNT(*) FROM ops_incidents WHERE status = 'OPEN'"
        ).fetchone()[0]
        summary_rows = con.execute(
            "SELECT break_class, severity, break_count FROM v_break_summary"
        ).fetchall()
    finally:
        con.close()

    return DeskAnalytics(
        total_trades=int(total_trades),
        total_breaks=int(total_breaks),
        open_incidents=int(open_incidents),
        break_summary=[
            BreakSummaryRow(break_class=r[0], severity=r[1], break_count=int(r[2]))
            for r in summary_rows
        ],
    )