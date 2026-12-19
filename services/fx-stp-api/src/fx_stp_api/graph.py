import asyncio
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import traceable
from pydantic import BaseModel, ConfigDict, Field

from fx_stp_api.context_builder import BuiltContext, build_context
from fx_stp_api.query_parser import QueryAnalysis, parse_and_resolve
from fx_stp_api.reranker import RerankedBundle, ScorerFn, rerank_rescored_bundle
from fx_stp_api.synthesizer import (
    PROMPT_HASH,
    PROMPT_VERSION,
    SynthesisResult,
    synthesize_diagnosis,
)
from fx_stp_api.temporal_rescorer import RescoredBundle, rescore_retrieval_bundle
from fx_stp_api.vector_retriever import RetrievalBundle, retrieve_evidence
from rovo_shared.guardrails import redact_pii, screen_prompt_injection
from rovo_shared.schemas import BreakClass, InjectionCheckResult, TriageDiagnosis

ClassifierFn = Callable[[str], float]


class TriageGraphState(TypedDict, total=False):
    """Pure serializable state passed between LangGraph nodes (no live clients or callables)."""

    # Inputs
    raw_query: str
    explicit_ref: str | None
    reference_time_utc: datetime | None
    top_k_retrieval: int
    top_k_rerank: int

    # Gate 1 outputs
    redacted_query: str
    redacted_input_entities: list[str]
    input_injection_check: InjectionCheckResult
    blocked_by_gate1: bool

    # Pipeline stage outputs
    query_analysis: QueryAnalysis
    retrieval_bundle: RetrievalBundle
    rescored_bundle: RescoredBundle
    reranked_bundle: RerankedBundle
    built_context: BuiltContext
    synthesis_result: SynthesisResult
    diagnosis: TriageDiagnosis

    # Telemetry
    executed_nodes: list[str]
    node_latencies_ms: dict[str, float]


class TriageGraphResult(BaseModel):
    """Typed end-to-end result of one LangGraph triage run, ready for Step 20 FastAPI & audit logging."""

    model_config = ConfigDict(extra="forbid")

    audit_id: str
    redacted_query: str
    resolved_trade_id: str | None = None
    intent: str | None = None
    blocked_by_gate1: bool = False
    diagnosis: TriageDiagnosis
    served_parser_model: str | None = None
    served_synthesizer_model: str | None = None
    prompt_version: str = PROMPT_VERSION
    prompt_hash: str = PROMPT_HASH
    settlement_urgency_tier: str | None = None
    allowed_citation_ids: set[str] = Field(default_factory=set)
    redacted_entities: list[str] = Field(default_factory=list)
    indirect_injection_alerts: list[str] = Field(default_factory=list)
    executed_nodes: list[str] = Field(default_factory=list)
    node_latencies_ms: dict[str, float] = Field(default_factory=dict)
    total_latency_ms: float = Field(ge=0.0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)


def _record_node_telemetry(
    state: TriageGraphState,
    node_name: str,
    started_at: float,
) -> dict[str, Any]:
    elapsed_ms = round((time.perf_counter() - started_at) * 1000.0, 2)
    return {
        "executed_nodes": [*state.get("executed_nodes", []), node_name],
        "node_latencies_ms": {
            **state.get("node_latencies_ms", {}),
            node_name: elapsed_ms,
        },
    }


def _route_after_gate1(
    state: TriageGraphState,
) -> Literal["block_unsafe_input", "parse_and_resolve"]:
    check = state["input_injection_check"]
    return "block_unsafe_input" if check.is_suspicious else "parse_and_resolve"


def build_triage_graph(
    *,
    router: Any | None = None,
    scorer_fn: ScorerFn | None = None,
    classifier_fn: ClassifierFn | None = None,
    use_parser_llm: bool = True,
    max_context_chars: int = 12000,
    min_cross_encoder_prob: float = 0.02,
    min_confidence: float = 0.70,
):
    """Compiles the ROVO LangGraph state machine with dependencies injected via closures."""

    @traceable(name="gate1_input", run_type="chain")
    async def gate1_input_node(state: TriageGraphState) -> dict[str, Any]:
        t0 = time.perf_counter()
        raw_query = state["raw_query"]

        injection_check = screen_prompt_injection(
            raw_query,
            source="user_input",
            classifier_fn=classifier_fn,
        )
        redacted_query, found_pii = redact_pii(raw_query)

        return {
            "redacted_query": redacted_query,
            "redacted_input_entities": found_pii,
            "input_injection_check": injection_check,
            "blocked_by_gate1": injection_check.is_suspicious,
            **_record_node_telemetry(state, "gate1_input", t0),
        }

    @traceable(name="block_unsafe_input", run_type="chain")
    async def block_unsafe_input_node(state: TriageGraphState) -> dict[str, Any]:
        t0 = time.perf_counter()
        check = state["input_injection_check"]
        rules = ", ".join(check.matched_rules) or "suspicious_input"

        blocked_diagnosis = TriageDiagnosis(
            break_class="reference-data error",
            root_cause_summary=(
                "Request blocked by Gate 1 input guardrails due to suspected direct prompt injection. "
                "Downstream SQL, vector retrieval, and LLM synthesis were skipped."
            ),
            resolution_steps=[
                "Rephrase the operational query without instruction-override or prompt-exfiltration language.",
                "Escalate to the FX Operations Security team if this request originated from an automated upstream feed.",
            ],
            escalation_owner="FX Operations Security Lead",
            sla_deadline="Immediate security review",
            confidence_score=0.0,
            citations=[],
            requires_manual_escalation=True,
            guardrail_warnings=[
                f"Gate 1 blocked request: direct prompt injection detected "
                f"(rules={rules}, risk={check.risk_score:.2f})"
            ],
        )

        return {
            "diagnosis": blocked_diagnosis,
            "blocked_by_gate1": True,
            **_record_node_telemetry(state, "block_unsafe_input", t0),
        }

    @traceable(name="parse_and_resolve", run_type="chain")
    async def parse_and_resolve_node(state: TriageGraphState) -> dict[str, Any]:
        t0 = time.perf_counter()
        analysis = await asyncio.to_thread(
            parse_and_resolve,
            state["redacted_query"],
            explicit_ref=state.get("explicit_ref"),
            use_llm=use_parser_llm,
            router=router,
        )
        return {
            "query_analysis": analysis,
            **_record_node_telemetry(state, "parse_and_resolve", t0),
        }

    @traceable(name="retrieve_evidence", run_type="retriever")
    async def retrieve_evidence_node(state: TriageGraphState) -> dict[str, Any]:
        t0 = time.perf_counter()
        analysis = state["query_analysis"]
        bundle = await retrieve_evidence(
            state["redacted_query"],
            intent=analysis.parsed_intent.intent,
            trade_id=analysis.resolution.trade_id,
            suspected_break_class=analysis.parsed_intent.suspected_break_class,
            top_k=state.get("top_k_retrieval", 5),
        )
        return {
            "retrieval_bundle": bundle,
            **_record_node_telemetry(state, "retrieve_evidence", t0),
        }

    @traceable(name="rank_and_build_context", run_type="chain")
    async def rank_and_build_context_node(state: TriageGraphState) -> dict[str, Any]:
        t0 = time.perf_counter()
        bundle = state["retrieval_bundle"]
        top_k_rerank = state.get("top_k_rerank", 3)

        rescored = rescore_retrieval_bundle(
            bundle,
            reference_time_utc=state.get("reference_time_utc"),
        )
        reranked = await asyncio.to_thread(
            rerank_rescored_bundle,
            bundle.search_query,
            rescored,
            top_k_runbooks=top_k_rerank,
            top_k_incidents=top_k_rerank,
            scorer_fn=scorer_fn,
        )
        built = build_context(
            bundle,
            reranked,
            max_context_chars=max_context_chars,
            min_cross_encoder_prob=min_cross_encoder_prob,
            classifier_fn=classifier_fn,
        )

        return {
            "rescored_bundle": rescored,
            "reranked_bundle": reranked,
            "built_context": built,
            **_record_node_telemetry(state, "rank_and_build_context", t0),
        }

    @traceable(name="synthesize_and_verify", run_type="llm")
    async def synthesize_and_verify_node(state: TriageGraphState) -> dict[str, Any]:
        t0 = time.perf_counter()
        analysis = state["query_analysis"]
        bundle = state["retrieval_bundle"]
        built = state["built_context"]

        fallback_break_class: BreakClass | None = None
        if bundle.trade_facts and bundle.trade_facts.breaks:
            fallback_break_class = bundle.trade_facts.breaks[0].break_class  # type: ignore[assignment]
        elif analysis.parsed_intent.suspected_break_class is not None:
            fallback_break_class = analysis.parsed_intent.suspected_break_class

        synth = await asyncio.to_thread(
            synthesize_diagnosis,
            state["redacted_query"],
            built,
            fallback_break_class=fallback_break_class,
            min_confidence=min_confidence,
            router=router,
        )

        return {
            "synthesis_result": synth,
            "diagnosis": synth.diagnosis,
            **_record_node_telemetry(state, "synthesize_and_verify", t0),
        }

    workflow = StateGraph(TriageGraphState)
    workflow.add_node("gate1_input", gate1_input_node)
    workflow.add_node("block_unsafe_input", block_unsafe_input_node)
    workflow.add_node("parse_and_resolve", parse_and_resolve_node)
    workflow.add_node("retrieve_evidence", retrieve_evidence_node)
    workflow.add_node("rank_and_build_context", rank_and_build_context_node)
    workflow.add_node("synthesize_and_verify", synthesize_and_verify_node)

    workflow.add_edge(START, "gate1_input")
    workflow.add_conditional_edges(
        "gate1_input",
        _route_after_gate1,
        {
            "block_unsafe_input": "block_unsafe_input",
            "parse_and_resolve": "parse_and_resolve",
        },
    )
    workflow.add_edge("block_unsafe_input", END)
    workflow.add_edge("parse_and_resolve", "retrieve_evidence")
    workflow.add_edge("retrieve_evidence", "rank_and_build_context")
    workflow.add_edge("rank_and_build_context", "synthesize_and_verify")
    workflow.add_edge("synthesize_and_verify", END)

    return workflow.compile()


@lru_cache(maxsize=1)
def _get_default_graph():
    return build_triage_graph()


@traceable(name="rovo_triage_workflow", run_type="chain")
async def run_triage_workflow(
    query: str,
    *,
    explicit_ref: str | None = None,
    reference_time_utc: datetime | None = None,
    top_k_retrieval: int = 5,
    top_k_rerank: int = 3,
    router: Any | None = None,
    scorer_fn: ScorerFn | None = None,
    classifier_fn: ClassifierFn | None = None,
    use_parser_llm: bool = True,
) -> TriageGraphResult:
    """Executes the full Gate 1 -> Step 16 -> Step 17 -> Step 18 -> Step 19A LangGraph pipeline."""
    audit_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
    t0 = time.perf_counter()

    using_default_deps = (
        router is None
        and scorer_fn is None
        and classifier_fn is None
        and use_parser_llm is True
    )
    graph = (
        _get_default_graph()
        if using_default_deps
        else build_triage_graph(
            router=router,
            scorer_fn=scorer_fn,
            classifier_fn=classifier_fn,
            use_parser_llm=use_parser_llm,
        )
    )

    final_state: TriageGraphState = await graph.ainvoke(
        {
            "raw_query": query,
            "explicit_ref": explicit_ref,
            "reference_time_utc": reference_time_utc,
            "top_k_retrieval": top_k_retrieval,
            "top_k_rerank": top_k_rerank,
            "executed_nodes": [],
            "node_latencies_ms": {},
        }
    )

    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    analysis = final_state.get("query_analysis")
    reranked = final_state.get("reranked_bundle")
    built = final_state.get("built_context")
    synth = final_state.get("synthesis_result")

    all_redacted = set(final_state.get("redacted_input_entities", []))
    if built is not None:
        all_redacted.update(built.redacted_entities)

    return TriageGraphResult(
        audit_id=audit_id,
        redacted_query=final_state["redacted_query"],
        resolved_trade_id=analysis.resolution.trade_id if analysis else None,
        intent=analysis.parsed_intent.intent if analysis else None,
        blocked_by_gate1=bool(final_state.get("blocked_by_gate1", False)),
        diagnosis=final_state["diagnosis"],
        served_parser_model=analysis.served_model if analysis else None,
        served_synthesizer_model=synth.served_model if synth else None,
        prompt_version=synth.prompt_version if synth else PROMPT_VERSION,
        prompt_hash=synth.prompt_hash if synth else PROMPT_HASH,
        settlement_urgency_tier=(
            reranked.settlement_urgency.urgency_tier if reranked else None
        ),
        allowed_citation_ids=set(built.allowed_citation_ids) if built else set(),
        redacted_entities=sorted(all_redacted),
        indirect_injection_alerts=list(built.indirect_injection_alerts) if built else [],
        executed_nodes=list(final_state.get("executed_nodes", [])),
        node_latencies_ms=dict(final_state.get("node_latencies_ms", {})),
        total_latency_ms=total_ms,
        prompt_tokens=synth.prompt_tokens if synth else 0,
        completion_tokens=synth.completion_tokens if synth else 0,
        estimated_cost_usd=synth.estimated_cost_usd if synth else 0.0,
    )