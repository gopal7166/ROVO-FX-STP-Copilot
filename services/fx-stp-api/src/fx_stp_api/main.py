import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Literal

import duckdb
import pyodbc
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from fx_stp_api.audit_logger import (
    AuditRecord,
    get_audit_record,
    log_triage_audit,
    record_analyst_feedback,
)
from fx_stp_api.cache import TriageCache
from fx_stp_api.graph import TriageGraphResult, run_triage_workflow
from fx_stp_api.sql_retriever import DeskAnalytics, fetch_desk_analytics
from fx_stp_api.vector_retriever import _get_qdrant_client
from rovo_shared.config import settings
from rovo_shared.guardrails import redact_pii
from rovo_shared.schemas import TriageRequest, TriageResponse

WorkflowFn = Callable[..., Awaitable[TriageGraphResult]]


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "degraded"]
    dependencies: dict[str, bool]


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmed: bool
    feedback: str | None = Field(default=None, max_length=1000)


class FeedbackResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audit_id: str
    confirmed: bool
    updated: bool


def _check_mssql() -> bool:
    try:
        with pyodbc.connect(settings.mssql_conn_str, timeout=3) as conn:
            conn.cursor().execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False


def _check_duckdb() -> bool:
    try:
        db_path = settings.resolved_duckdb_path
        if not db_path.exists():
            return False
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            con.execute("SELECT 1").fetchone()
        finally:
            con.close()
        return True
    except Exception:
        return False


def _check_qdrant() -> bool:
    try:
        _get_qdrant_client().get_collections()
        return True
    except Exception:
        return False


def create_app(
    *,
    workflow_fn: WorkflowFn | None = None,
    cache: TriageCache | None = None,
) -> FastAPI:
    """FastAPI application factory with injectable workflow & cache for clean testing."""
    app = FastAPI(
        title="ROVO FX STP Copilot API",
        version="0.1.0",
        description="Enterprise FX Post-Trade Operations & Break-Resolution Copilot API.",
    )

    active_workflow: WorkflowFn = workflow_fn or run_triage_workflow
    active_cache = cache or TriageCache()

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        mssql_ok, duckdb_ok, qdrant_ok, redis_ok = await asyncio.gather(
            asyncio.to_thread(_check_mssql),
            asyncio.to_thread(_check_duckdb),
            asyncio.to_thread(_check_qdrant),
            asyncio.to_thread(active_cache.ping),
        )
        deps = {
            "mssql": mssql_ok,
            "duckdb": duckdb_ok,
            "qdrant": qdrant_ok,
            "redis": redis_ok,
        }
        status: Literal["ok", "degraded"] = "ok" if all(deps.values()) else "degraded"
        return HealthResponse(status=status, dependencies=deps)

    @app.post("/v1/triage", response_model=TriageResponse)
    async def triage(request: TriageRequest) -> TriageResponse:
        t0 = time.perf_counter()
        redacted_input, input_pii = redact_pii(request.query)
        cache_key = active_cache.make_key(
            request.query,
            explicit_ref=request.trade_ref,
        )

        cached_result = await asyncio.to_thread(active_cache.get, cache_key)

        if cached_result is not None:
            fresh_audit_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
            origin_audit_id: str | None = cached_result.audit_id
            graph_result = cached_result
            merged_redacted = sorted(set(cached_result.redacted_entities) | set(input_pii))
            redacted_query = redacted_input
            is_cached = True
        else:
            graph_result = await active_workflow(
                request.query,
                explicit_ref=request.trade_ref,
            )
            fresh_audit_id = graph_result.audit_id
            origin_audit_id = None
            merged_redacted = list(graph_result.redacted_entities)
            redacted_query = graph_result.redacted_query
            is_cached = False
            await asyncio.to_thread(active_cache.set, cache_key, graph_result)

        latency_ms = max(0, int(round((time.perf_counter() - t0) * 1000.0)))

        response = TriageResponse(
            audit_id=fresh_audit_id,
            trade_id=graph_result.resolved_trade_id,
            redacted_query=redacted_query,
            redacted_entities=merged_redacted,
            diagnosis=graph_result.diagnosis,
            cached=is_cached,
            latency_ms=latency_ms,
        )

        await asyncio.to_thread(
            log_triage_audit,
            response=response,
            graph_result=graph_result,
            analyst_id=request.analyst_id,
            analyst_role=request.analyst_role,
            origin_audit_id=origin_audit_id,
        )

        return response

    @app.post("/v1/triage/{audit_id}/feedback", response_model=FeedbackResponse)
    async def submit_feedback(
        audit_id: str,
        payload: FeedbackRequest,
    ) -> FeedbackResponse:
        updated = await asyncio.to_thread(
            record_analyst_feedback,
            audit_id,
            confirmed=payload.confirmed,
            feedback=payload.feedback,
        )
        if not updated:
            raise HTTPException(status_code=404, detail=f"Audit ID '{audit_id}' not found.")

        return FeedbackResponse(
            audit_id=audit_id,
            confirmed=payload.confirmed,
            updated=True,
        )

    @app.get("/v1/audit/{audit_id}", response_model=AuditRecord)
    async def fetch_audit(audit_id: str) -> AuditRecord:
        record = await asyncio.to_thread(get_audit_record, audit_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"Audit ID '{audit_id}' not found.")
        return record

    @app.get("/v1/analytics/breaks", response_model=DeskAnalytics)
    async def break_analytics() -> DeskAnalytics:
        return await asyncio.to_thread(fetch_desk_analytics)

    return app


app = create_app()