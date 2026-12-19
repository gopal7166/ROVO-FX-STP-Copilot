from types import SimpleNamespace

from fx_stp_api.query_parser import parse_and_resolve
from rovo_shared.llm_gateway import build_llm_router


class _FailingRouter:
    """Simulates a total multi-provider outage to test deterministic fallback."""

    def completion(self, **kwargs):
        raise RuntimeError("Simulated total LLM gateway outage")


class _HallucinatingRefRouter:
    """Simulates an LLM inventing a nonexistent trade ID."""

    def completion(self, **kwargs):
        content = (
            '{"intent": "triage_break", '
            '"extracted_ref": "TRD-9999-9999", '
            '"suspected_break_class": "SSI mismatch"}'
        )
        return SimpleNamespace(
            model="groq/openai/gpt-oss-20b",
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=15),
        )


def test_live_litellm_primary_routing_across_intents() -> None:
    # 1. Trade break triage + SQL crosswalk resolution
    triage = parse_and_resolve("Why did CPTY30000076 fail with an expired correspondent BIC?")
    assert triage.parser_mode == "litellm"
    assert "gpt-oss-20b" in triage.served_model
    assert triage.parsed_intent.intent in ("triage_break", "inspect_ssi")
    assert triage.parsed_intent.suspected_break_class == "SSI mismatch"
    assert triage.resolution.trade_id == "TRD-2026-0076"

    # 2. Desk-wide analytics query (no trade ID)
    analytics = parse_and_resolve("Give me a breakdown of all open FX breaks by break class.")
    assert analytics.parser_mode == "litellm"
    assert analytics.parsed_intent.intent == "analytics_summary"
    assert analytics.resolution.trade_id is None

    # 3. General SOP policy query (no trade ID, break class MUST still be extracted)
    sop = parse_and_resolve(
        "What is the escalation procedure and SLA when we have insufficient funds?"
    )
    assert sop.parser_mode == "litellm"
    assert sop.parsed_intent.intent == "general_sop"
    assert sop.parsed_intent.suspected_break_class == "insufficient funds"
    assert sop.resolution.trade_id is None


def test_live_litellm_cross_provider_failover_groq_to_gemini() -> None:
    # Break Groq credentials on purpose; LiteLLM Router MUST automatically fail over to Gemini
    broken_groq_router = build_llm_router(
        groq_api_key="gsk_intentionally_invalid_key",
        num_retries=0,
    )
    result = parse_and_resolve(
        "Why did CPTY30000076 fail with an expired correspondent BIC?",
        router=broken_groq_router,
    )
    assert result.parser_mode == "litellm"
    assert "gemini" in result.served_model.lower()
    assert result.parsed_intent.suspected_break_class == "SSI mismatch"
    assert result.resolution.trade_id == "TRD-2026-0076"


def test_llm_hallucinated_ref_is_rejected_by_sql_verifier() -> None:
    result = parse_and_resolve(
        "Check that broken trade from earlier",
        router=_HallucinatingRefRouter(),
    )
    assert result.parser_mode == "litellm"
    assert result.parsed_intent.extracted_ref == "TRD-9999-9999"
    assert result.resolution.trade_id is None
    assert result.resolution.matched_via == "not_found"


def test_graceful_degradation_when_all_providers_fail() -> None:
    result = parse_and_resolve(
        "Why did CPTY30000076 hit ERR_SSI_001?",
        router=_FailingRouter(),
    )
    assert result.parser_mode == "fallback"
    assert result.served_model == "deterministic-fallback"
    assert result.parsed_intent.intent == "triage_break"
    assert result.parsed_intent.suspected_break_class == "SSI mismatch"
    assert result.resolution.trade_id == "TRD-2026-0076"