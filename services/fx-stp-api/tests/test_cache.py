from fx_stp_api.cache import TriageCache, build_cache_key, is_cacheable
from fx_stp_api.graph import TriageGraphResult
from rovo_shared.schemas import Citation, TriageDiagnosis


class _InMemoryRedis:
    """Fast dict-backed fake for deterministic unit testing."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[int, str]] = {}

    def ping(self) -> bool:
        return True

    def get(self, key: str) -> str | None:
        entry = self.store.get(key)
        return entry[1] if entry is not None else None

    def setex(self, key: str, ttl: int, value: str) -> bool:
        self.store[key] = (ttl, value)
        return True

    def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0


class _DownRedis:
    """Simulates a Redis network outage to verify fail-open resilience."""

    def ping(self) -> bool:
        raise ConnectionError("Simulated Redis outage")

    def get(self, key: str) -> str | None:
        raise ConnectionError("Simulated Redis outage")

    def setex(self, key: str, ttl: int, value: str) -> bool:
        raise ConnectionError("Simulated Redis outage")

    def delete(self, key: str) -> int:
        raise ConnectionError("Simulated Redis outage")


def _sample_result(**overrides) -> TriageGraphResult:
    base = TriageGraphResult(
        audit_id="AUD-TEST12345678",
        redacted_query="Why did CPTY30000076 fail?",
        resolved_trade_id="TRD-2026-0076",
        intent="triage_break",
        blocked_by_gate1=False,
        diagnosis=TriageDiagnosis(
            break_class="SSI mismatch",
            root_cause_summary="Counterparty MT300 :57A: quoted expired v1 correspondent BIC.",
            resolution_steps=["Request MT300 AMND quoting active v2 correspondent BIC."],
            escalation_owner="FX Static Data Lead",
            sla_deadline="90 minutes before cutoff",
            confidence_score=0.94,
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
        executed_nodes=[
            "gate1_input",
            "parse_and_resolve",
            "retrieve_evidence",
            "rank_and_build_context",
            "synthesize_and_verify",
        ],
        node_latencies_ms={"gate1_input": 1.2},
        total_latency_ms=420.5,
        prompt_tokens=1500,
        completion_tokens=220,
        estimated_cost_usd=0.0012,
    )
    return base.model_copy(update=overrides)


def test_cache_key_normalizes_text_pii_and_busts_on_prompt_hash() -> None:
    k1 = build_cache_key("  Why did   CPTY30000076 fail for ops@bank.com? ")
    k2 = build_cache_key("why did cpty30000076 fail for trader@otherbank.com?")

    # Whitespace, case, and redacted PII collapse to the exact same key
    assert k1 == k2
    assert "ops@bank.com" not in k1

    # Different explicit_ref or different prompt_hash produces a distinct key
    k_ref = build_cache_key("Why did CPTY30000076 fail?", explicit_ref="TRD-2026-0076")
    k_new_prompt = build_cache_key(
        "  Why did   CPTY30000076 fail for ops@bank.com? ",
        prompt_hash="deadbeef1234",
    )
    assert k_ref != k1
    assert k_new_prompt != k1


def test_cache_admits_clean_results_and_rejects_blocks_fallbacks_and_quarantines() -> None:
    cache = TriageCache(client=_InMemoryRedis(), default_ttl_seconds=120)
    key = cache.make_key("Why did CPTY30000076 fail?")

    clean = _sample_result()
    assert is_cacheable(clean) is True
    assert cache.set(key, clean) is True

    restored = cache.get(key)
    assert restored is not None
    assert restored.resolved_trade_id == "TRD-2026-0076"
    assert restored.allowed_citation_ids == {"TRD-2026-0076", "RB-001#sec-3"}
    assert restored.diagnosis.break_class == "SSI mismatch"

    # Negative-caching guards: none of these may be stored
    blocked = _sample_result(blocked_by_gate1=True)
    fallback = _sample_result(served_synthesizer_model="deterministic-fallback")
    quarantined = _sample_result(
        indirect_injection_alerts=["Indirect prompt injection quarantined in MSG-IN-0076"]
    )
    for unsafe in (blocked, fallback, quarantined):
        assert is_cacheable(unsafe) is False
        assert cache.set(f"{key}:unsafe", unsafe) is False
        assert cache.get(f"{key}:unsafe") is None


def test_cache_fails_open_on_redis_outage_and_corrupt_payload() -> None:
    down_cache = TriageCache(client=_DownRedis())
    assert down_cache.ping() is False
    assert down_cache.get("any-key") is None
    assert down_cache.set("any-key", _sample_result()) is False
    assert down_cache.delete("any-key") is False

    # Corrupt JSON in Redis must degrade to a clean cache miss (never raise ValidationError)
    mem = _InMemoryRedis()
    mem.setex("corrupt-key", 60, "{not valid json")
    corrupt_cache = TriageCache(client=mem)
    assert corrupt_cache.get("corrupt-key") is None


def test_live_redis_roundtrip_and_cleanup() -> None:
    cache = TriageCache(default_ttl_seconds=30, namespace="rovo:test")
    assert cache.ping() is True

    key = cache.make_key("Live Redis smoke check for TRD-2026-0076")
    sample = _sample_result()
    try:
        assert cache.set(key, sample, ttl_seconds=30) is True
        loaded = cache.get(key)
        assert loaded is not None
        assert loaded.audit_id == sample.audit_id
        assert loaded.diagnosis.citations[0].source_id == "RB-001#sec-3"
    finally:
        cache.delete(key)