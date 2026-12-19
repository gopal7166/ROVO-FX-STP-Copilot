import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pyodbc
from pydantic import BaseModel, ConfigDict

from fx_stp_api.graph import TriageGraphResult
from rovo_shared.config import settings
from rovo_shared.schemas import TriageResponse


class AuditRecord(BaseModel):
    """Typed read view of a persisted dbo.copilot_audit_log row."""

    model_config = ConfigDict(extra="forbid")

    audit_id: str
    analyst_id: str
    analyst_role: str
    trade_id: str | None
    raw_query_redacted: str
    predicted_break_class: str | None
    retrieved_evidence_json: str
    model_version: str
    prompt_version: str
    response_json: str
    confidence_score: float | None
    analyst_confirmed: bool | None
    analyst_feedback: str | None
    created_at_utc: str


def _utc_now_naive() -> datetime:
    """Returns naive UTC datetime compatible with SQL Server datetime2 columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def log_triage_audit(
    *,
    response: TriageResponse,
    graph_result: TriageGraphResult,
    analyst_id: str,
    analyst_role: str,
    origin_audit_id: str | None = None,
) -> str:
    """Persists an immutable compliance record to dbo.copilot_audit_log for every triage call."""
    if graph_result.blocked_by_gate1:
        model_version = "gate1-blocked"
    else:
        model_version = graph_result.served_synthesizer_model or "deterministic-fallback"

    prompt_version = f"{graph_result.prompt_version}#{graph_result.prompt_hash}"

    evidence_payload: dict[str, Any] = {
        "cached": response.cached,
        "origin_audit_id": origin_audit_id,
        "intent": graph_result.intent,
        "blocked_by_gate1": graph_result.blocked_by_gate1,
        "settlement_urgency_tier": graph_result.settlement_urgency_tier,
        "allowed_citation_ids": sorted(graph_result.allowed_citation_ids),
        "indirect_injection_alerts": graph_result.indirect_injection_alerts,
        "served_parser_model": graph_result.served_parser_model,
        "executed_nodes": graph_result.executed_nodes,
        "node_latencies_ms": graph_result.node_latencies_ms,
        "prompt_tokens": graph_result.prompt_tokens,
        "completion_tokens": graph_result.completion_tokens,
        "estimated_cost_usd": graph_result.estimated_cost_usd,
    }

    with pyodbc.connect(settings.mssql_conn_str, timeout=10) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO dbo.copilot_audit_log (
                audit_id,
                analyst_id,
                analyst_role,
                trade_id,
                raw_query_redacted,
                predicted_break_class,
                retrieved_evidence_json,
                model_version,
                prompt_version,
                response_json,
                confidence_score,
                analyst_confirmed,
                analyst_feedback,
                created_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
            """,
            (
                response.audit_id[:64],
                analyst_id.strip()[:128],
                analyst_role.strip()[:32],
                response.trade_id[:64] if response.trade_id else None,
                response.redacted_query,
                response.diagnosis.break_class[:64],
                json.dumps(evidence_payload, sort_keys=True),
                model_version[:64],
                prompt_version[:64],
                response.model_dump_json(),
                Decimal(str(round(response.diagnosis.confidence_score, 4))),
                _utc_now_naive(),
            ),
        )
        conn.commit()

    return response.audit_id


def record_analyst_feedback(
    audit_id: str,
    *,
    confirmed: bool,
    feedback: str | None = None,
) -> bool:
    """Updates human-in-the-loop analyst confirmation & feedback on an existing audit row."""
    cleaned_feedback = feedback.strip()[:1000] if feedback and feedback.strip() else None

    with pyodbc.connect(settings.mssql_conn_str, timeout=10) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE dbo.copilot_audit_log
            SET analyst_confirmed = ?, analyst_feedback = ?
            WHERE audit_id = ?
            """,
            (confirmed, cleaned_feedback, audit_id.strip()[:64]),
        )
        updated = cur.rowcount > 0
        conn.commit()

    return updated


def get_audit_record(audit_id: str) -> AuditRecord | None:
    """Fetches a single persisted audit entry by audit_id."""
    with pyodbc.connect(settings.mssql_conn_str, timeout=10) as conn:
        row = conn.cursor().execute(
            """
            SELECT audit_id, analyst_id, analyst_role, trade_id, raw_query_redacted,
                   predicted_break_class, retrieved_evidence_json, model_version,
                   prompt_version, response_json, confidence_score,
                   analyst_confirmed, analyst_feedback, created_at_utc
            FROM dbo.copilot_audit_log
            WHERE audit_id = ?
            """,
            (audit_id.strip()[:64],),
        ).fetchone()

    if row is None:
        return None

    return AuditRecord(
        audit_id=row.audit_id,
        analyst_id=row.analyst_id,
        analyst_role=row.analyst_role,
        trade_id=row.trade_id,
        raw_query_redacted=row.raw_query_redacted,
        predicted_break_class=row.predicted_break_class,
        retrieved_evidence_json=row.retrieved_evidence_json,
        model_version=row.model_version,
        prompt_version=row.prompt_version,
        response_json=row.response_json,
        confidence_score=(
            float(row.confidence_score) if row.confidence_score is not None else None
        ),
        analyst_confirmed=(
            bool(row.analyst_confirmed) if row.analyst_confirmed is not None else None
        ),
        analyst_feedback=row.analyst_feedback,
        created_at_utc=(
            row.created_at_utc.isoformat()
            if hasattr(row.created_at_utc, "isoformat")
            else str(row.created_at_utc)
        ),
    )


def delete_audit_record(audit_id: str) -> bool:
    """Utility used by automated tests to clean up synthetic audit rows."""
    with pyodbc.connect(settings.mssql_conn_str, timeout=10) as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM dbo.copilot_audit_log WHERE audit_id = ?",
            (audit_id.strip()[:64],),
        )
        deleted = cur.rowcount > 0
        conn.commit()

    return deleted