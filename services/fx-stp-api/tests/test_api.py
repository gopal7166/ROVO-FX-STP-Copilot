import json

from fastapi.testclient import TestClient

from fx_stp_api.audit_logger import delete_audit_record, get_audit_record
from fx_stp_api.cache import TriageCache
from fx_stp_api.graph import TriageGraphResult
from fx_stp_api.main import create_app
from rovo_shared.schemas import Citation, TriageDiagnosis


class _InMemoryRedis:
    def __init__(self) -> None:
        self.store: dict[str, tuple[int, str]] = {}

    def ping(self) -> bool:
        return True

    def get(self, key: str) -> str | None:
        item = self.store.get(key)
        return item[1] if item is not None else None

    def setex(self, key: str, ttl: int, value: str) -> bool:
        self.store[key] = (ttl, value)
        return True

    def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0


def test_health_and_analytics_endpoints_live() -> None:
    client = TestClient(create_app())

    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    body = health_resp.json()
    assert body["status"] == "ok"
    assert body["dependencies"] == {
        "mssql": True,
        "duckdb": True,
        "qdrant": True,
        "redis": True,
    }

    analytics_resp = client.get("/v1/analytics/breaks")
    assert analytics_resp.status_code == 200
    metrics = analytics_resp.json()
    assert metrics["total_trades"] == 100
    assert metrics["total_breaks"] == 25
    assert metrics["open_incidents"] == 10
    assert len(metrics["break_summary"]) == 5


def test_triage_cache_hit_distinct_audit_ids_and_feedback_lifecycle() -> None:
    calls: list[str] = []

    async def _stub_workflow(query: str, *, explicit_ref: str | None = None) -> TriageGraphResult:
        calls.append(query)
        return TriageGraphResult(
            audit_id="AUD-STUB00000001",
            redacted_query="Why did CPTY30000076 fail for [REDACTED_EMAIL]?",
            resolved_trade_id="TRD-2026-0076",
            intent="triage_break",
            blocked_by_gate1=False,
            diagnosis=TriageDiagnosis(
                break_class="SSI mismatch",
                root_cause_summary="Inbound MT300 :57A: quoted expired v1 correspondent BIC.",
                resolution_steps=["Request MT300 AMND quoting active v2 correspondent BIC."],
                escalation_owner="FX Static Data Lead",
                sla_deadline="90 minutes before cutoff",
                confidence_score=0.95,
                citations=[
                    Citation(
                        source_id="RB-001#sec-3",
                        source_type="runbook",
                        excerpt="Request MT300 AMND with active v2 BIC.",
                    )
                ],
            ),
            served_parser_model="groq/openai/gpt-oss-20b",
            served_synthesizer_model="gemini/gemini-3.8-flash",
            settlement_urgency_tier="CRITICAL",
            allowed_citation_ids={"TRD-2026-0076", "RB-001#sec-3"},
            redacted_entities=["EMAIL"],
            executed_nodes=[
                "gate1_input",
                "parse_and_resolve",
                "retrieve_evidence",
                "rank_and_build_context",
                "synthesize_and_verify",
            ],
            node_latencies_ms={"gate1_input": 1.0},
            total_latency_ms=350.0,
        )

    cache = TriageCache(client=_InMemoryRedis(), default_ttl_seconds=120)
    client = TestClient(create_app(workflow_fn=_stub_workflow, cache=cache))
    created_audit_ids: list[str] = []

    try:
        # 1. Cache MISS -> runs workflow + logs audit row 1
        r1 = client.post(
            "/v1/triage",
            json={
                "query": "Why did CPTY30000076 fail for ops@bank.com?",
                "analyst_id": "gopal.ops",
                "analyst_role": "analyst",
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        created_audit_ids.append(d1["audit_id"])
        assert d1["cached"] is False
        assert d1["trade_id"] == "TRD-2026-0076"
        assert "ops@bank.com" not in d1["redacted_query"]
        assert len(calls) == 1

        # 2. Cache HIT -> skips workflow, mints FRESH audit_id, logs audit row 2
        r2 = client.post(
            "/v1/triage",
            json={
                "query": "  why did cpty30000076 fail for supervisor@bank.com? ",
                "analyst_id": "lead.supervisor",
                "analyst_role": "supervisor",
            },
        )
        assert r2.status_code == 200
        d2 = r2.json()
        created_audit_ids.append(d2["audit_id"])
        assert d2["cached"] is True
        assert d2["audit_id"] != d1["audit_id"]
        assert len(calls) == 1  # Workflow was NOT re-executed

        # Verify audit row 2 recorded cached=True, origin_audit_id, and scrubbed PII
        audit_row_2 = get_audit_record(d2["audit_id"])
        assert audit_row_2 is not None
        assert audit_row_2.analyst_id == "lead.supervisor"
        assert "supervisor@bank.com" not in audit_row_2.raw_query_redacted
        evidence_2 = json.loads(audit_row_2.retrieved_evidence_json)
        assert evidence_2["cached"] is True
        assert evidence_2["origin_audit_id"] == d1["audit_id"]

        # 3. Submit analyst feedback & verify via GET /v1/audit/{audit_id}
        fb = client.post(
            f"/v1/triage/{d1['audit_id']}/feedback",
            json={"confirmed": True, "feedback": "Confirmed expired v1 BIC with Citibank."},
        )
        assert fb.status_code == 200
        assert fb.json()["updated"] is True

        fetched = client.get(f"/v1/audit/{d1['audit_id']}")
        assert fetched.status_code == 200
        audit_data = fetched.json()
        assert audit_data["analyst_confirmed"] is True
        assert "Citibank" in audit_data["analyst_feedback"]

        # 4. Unknown audit_id returns clean 404
        assert client.get("/v1/audit/AUD-DOESNOTEXIST").status_code == 404
        assert (
            client.post(
                "/v1/triage/AUD-DOESNOTEXIST/feedback",
                json={"confirmed": False},
            ).status_code
            == 404
        )
    finally:
        for aid in created_audit_ids:
            delete_audit_record(aid)


def test_live_end_to_end_triage_endpoint_with_redis_and_sql_audit() -> None:
    live_cache = TriageCache(default_ttl_seconds=60, namespace="rovo:apitest")
    client = TestClient(create_app(cache=live_cache))
    query = "Why did CPTY30000076 fail with an expired correspondent BIC?"
    cache_key = live_cache.make_key(query)
    created_audit_ids: list[str] = []

    try:
        live_cache.delete(cache_key)

        resp = client.post(
            "/v1/triage",
            json={
                "query": query,
                "analyst_id": "gopal.ops",
                "analyst_role": "analyst",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        created_audit_ids.append(body["audit_id"])

        assert body["cached"] is False
        assert body["trade_id"] == "TRD-2026-0076"
        assert body["diagnosis"]["break_class"] == "SSI mismatch"
        assert len(body["diagnosis"]["citations"]) >= 1
        assert isinstance(body["latency_ms"], int)

        # Verify SQL Server audit log captured the live run
        persisted = get_audit_record(body["audit_id"])
        assert persisted is not None
        assert persisted.trade_id == "TRD-2026-0076"
        assert persisted.predicted_break_class == "SSI mismatch"
    finally:
        live_cache.delete(cache_key)
        for aid in created_audit_ids:
            delete_audit_record(aid)