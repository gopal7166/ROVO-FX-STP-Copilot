import asyncio
import json
from datetime import date, datetime, time, timezone
from types import SimpleNamespace

from fx_stp_api.context_builder import BuiltContext, build_context
from fx_stp_api.reranker import rerank_rescored_bundle
from fx_stp_api.synthesizer import PROMPT_HASH, PROMPT_VERSION, synthesize_diagnosis
from fx_stp_api.temporal_rescorer import rescore_retrieval_bundle
from fx_stp_api.vector_retriever import retrieve_evidence
from rovo_shared.llm_gateway import build_llm_router


class _MockRouter:
    def __init__(self, content: str, model: str = "gemini/gemini-3.8-flash") -> None:
        self._content = content
        self._model = model

    def completion(self, **kwargs):
        return SimpleNamespace(
            model=self._model,
            choices=[SimpleNamespace(message=SimpleNamespace(content=self._content))],
            usage=SimpleNamespace(prompt_tokens=150, completion_tokens=90),
        )


class _FailingRouter:
    def completion(self, **kwargs):
        raise RuntimeError("Simulated total synthesis outage")


def test_synthesizer_enforces_gate3_citations_policy_and_injection_alerts() -> None:
    payload = json.dumps(
        {
            "break_class": "SSI mismatch",
            "root_cause_summary": "Inbound MT300 :57A: quoted expired v1 correspondent BIC.",
            "resolution_steps": [
                "Request MT300 AMND from counterparty confirmations desk.",
                "Force-release the uncovered payment to avoid cutoff miss.",
            ],
            "escalation_owner": "FX Static Data Lead",
            "sla_deadline": "90 minutes before cutoff",
            "confidence_score": 0.93,
            "citations": [
                {
                    "source_id": "RB-001#sec-3",
                    "source_type": "runbook",
                    "excerpt": "Request MT300 AMND quoting active v2 correspondent BIC.",
                },
                {
                    "source_id": "RB-999#sec-9",
                    "source_type": "runbook",
                    "excerpt": "Fabricated citation that must be stripped by Gate 3.",
                },
            ],
        }
    )

    ctx = BuiltContext(
        context_text="Sample verified evidence containing RB-001#sec-3.",
        allowed_citation_ids={"RB-001#sec-3", "TRD-2026-0076"},
        included_runbook_ids=["RB-001#sec-3"],
        indirect_injection_alerts=[
            "Indirect prompt injection quarantined in MSG-0076-IN (rules=role_hijack, risk=0.65)"
        ],
        estimated_tokens=20,
    )

    result = synthesize_diagnosis(
        "Why did TRD-2026-0076 fail?",
        ctx,
        router=_MockRouter(payload),
    )

    assert result.synthesis_mode == "litellm"
    assert result.prompt_version == PROMPT_VERSION
    assert result.prompt_hash == PROMPT_HASH
    assert [c.source_id for c in result.diagnosis.citations] == ["RB-001#sec-3"]
    assert result.diagnosis.requires_manual_escalation is True
    assert any("RB-999#sec-9" in w for w in result.diagnosis.guardrail_warnings)
    assert any("Policy violation" in w for w in result.diagnosis.guardrail_warnings)
    assert any("Indirect prompt injection quarantined" in w for w in result.diagnosis.guardrail_warnings)


def test_synthesizer_fails_closed_on_outage_and_invalid_schema() -> None:
    ctx = BuiltContext(
        context_text="Minimal evidence.",
        allowed_citation_ids={"TRD-2026-0076"},
        estimated_tokens=5,
    )

    outage = synthesize_diagnosis(
        "Why did TRD-2026-0076 fail?",
        ctx,
        fallback_break_class="SSI mismatch",
        router=_FailingRouter(),
    )
    assert outage.synthesis_mode == "fallback"
    assert outage.served_model == "deterministic-fallback"
    assert outage.diagnosis.break_class == "SSI mismatch"
    assert outage.diagnosis.confidence_score == 0.0
    assert outage.diagnosis.requires_manual_escalation is True

    bad_schema = synthesize_diagnosis(
        "Why did TRD-2026-0076 fail?",
        ctx,
        fallback_break_class="cutoff miss",
        router=_MockRouter('{"break_class": "invented_class", "confidence_score": 5.0}'),
    )
    assert bad_schema.synthesis_mode == "fallback"
    assert bad_schema.diagnosis.break_class == "cutoff miss"
    assert bad_schema.diagnosis.requires_manual_escalation is True


def _prepare_live_ssi_context() -> BuiltContext:
    bundle = asyncio.run(
        retrieve_evidence(
            "Why did CPTY30000076 fail with an expired correspondent BIC?",
            intent="triage_break",
            trade_id="TRD-2026-0076",
            top_k=5,
        )
    )
    assert bundle.trade_facts is not None

    val_date = date.fromisoformat(bundle.trade_facts.trade.value_date[:10])
    near_cutoff = datetime.combine(val_date, time(14, 30), tzinfo=timezone.utc)
    rescored = rescore_retrieval_bundle(bundle, reference_time_utc=near_cutoff)
    reranked = rerank_rescored_bundle(
        bundle.search_query,
        rescored,
        top_k_runbooks=3,
        top_k_incidents=3,
    )
    return build_context(bundle, reranked)


def test_live_synthesis_primary_gemini_and_cross_provider_failover_to_groq() -> None:
    ctx = _prepare_live_ssi_context()
    query = "Why did TRD-2026-0076 fail and what are the exact resolution steps and SLA?"

    # 1. Primary path: Gemini (gemini-3.8-flash) via LiteLLM
    primary = synthesize_diagnosis(
        query,
        ctx,
        fallback_break_class="SSI mismatch",
    )
    assert primary.synthesis_mode == "litellm"
    assert any(m in primary.served_model.lower() for m in ("gemini", "gpt-oss-20b"))
    assert primary.diagnosis.break_class == "SSI mismatch"
    assert len(primary.diagnosis.resolution_steps) >= 1
    assert len(primary.diagnosis.citations) >= 1
    assert all(c.source_id in ctx.allowed_citation_ids for c in primary.diagnosis.citations)
    assert primary.diagnosis.confidence_score >= 0.70
    assert primary.diagnosis.requires_manual_escalation is False
    assert primary.prompt_tokens > 0

    # 2. Live cross-provider failover: break Google key -> LiteLLM fails over to Groq
    broken_gemini_router = build_llm_router(
        google_api_key="AIza_intentionally_invalid_key",
        num_retries=0,
    )
    failover = synthesize_diagnosis(
        query,
        ctx,
        fallback_break_class="SSI mismatch",
        router=broken_gemini_router,
    )
    assert failover.synthesis_mode == "litellm"
    assert "gpt-oss-20b" in failover.served_model.lower()
    assert failover.diagnosis.break_class == "SSI mismatch"
    assert len(failover.diagnosis.citations) >= 1
    assert all(c.source_id in ctx.allowed_citation_ids for c in failover.diagnosis.citations)