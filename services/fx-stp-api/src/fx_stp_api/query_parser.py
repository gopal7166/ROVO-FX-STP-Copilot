from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from fx_stp_api.resolver import (
    ResolutionResult,
    extract_ref_candidates,
    resolve_from_query,
    resolve_trade_ref,
)
from rovo_shared.llm_gateway import call_llm
from rovo_shared.schemas import BreakClass, IntentType, ParsedIntent

PARSER_SYSTEM_PROMPT = """You are an FX post-trade query router.
Classify the analyst's query into one intent, extract any trade/SWIFT/break reference if present, and extract the relevant break class whenever one is mentioned or implied.

Intents:
- triage_break: investigate why a specific trade or break failed
- inspect_ssi: inspect Settlement Standing Instructions (SSI / correspondent BIC / account)
- check_cutoff: check currency settlement cutoffs, value dates, or market holidays
- analytics_summary: desk-wide counts, trends, breakdowns, or open-break summaries
- general_sop: general policy, escalation owner, SLA, or runbook procedure question without a specific trade

Field rules:
- extracted_ref: return the trade/SWIFT/break ID if present, otherwise null.
- suspected_break_class: MUST be populated whenever the query mentions or implies one of the 5 break classes ("SSI mismatch", "cutoff miss", "confirmation mismatch", "insufficient funds", "reference-data error") — INCLUDING for general_sop, inspect_ssi, and check_cutoff questions. Return null ONLY when no break class is mentioned or implied (for example, a desk-wide breakdown across all break classes)."""

# Explicit strict-mode JSON Schema supported across both Groq and Gemini 2.0+ via LiteLLM
PARSED_INTENT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["intent", "extracted_ref", "suspected_break_class"],
    "properties": {
        "intent": {
            "type": "string",
            "enum": [
                "triage_break",
                "inspect_ssi",
                "check_cutoff",
                "analytics_summary",
                "general_sop",
            ],
        },
        "extracted_ref": {
            "anyOf": [{"type": "string"}, {"type": "null"}],
        },
        "suspected_break_class": {
            "anyOf": [
                {
                    "type": "string",
                    "enum": [
                        "SSI mismatch",
                        "cutoff miss",
                        "confirmation mismatch",
                        "insufficient funds",
                        "reference-data error",
                    ],
                },
                {"type": "null"},
            ],
        },
    },
}


class QueryAnalysis(BaseModel):
    """Combined output of Step 16A (SQL crosswalk) + Step 16B (LiteLLM intent parser)."""

    model_config = ConfigDict(extra="forbid")

    parsed_intent: ParsedIntent
    resolution: ResolutionResult
    parser_mode: Literal["litellm", "fallback"]
    served_model: str


def _fallback_parse_intent(query: str) -> ParsedIntent:
    """Last-resort deterministic parser if every LLM provider in the router is unreachable."""
    q = query.lower()
    candidates = extract_ref_candidates(query)
    extracted_ref = candidates[0] if candidates else None

    suspected: BreakClass | None = None
    if any(k in q for k in ("ssi", "57a", "correspondent bic", "err_ssi")):
        suspected = "SSI mismatch"
    elif any(k in q for k in ("cutoff", "holiday", "late release", "err_cut")):
        suspected = "cutoff miss"
    elif any(k in q for k in ("confirmation", "tag 36", "rate mismatch", "err_conf")):
        suspected = "confirmation mismatch"
    elif any(k in q for k in ("insufficient", "liquidity", "nostro", "shortfall", "err_liq")):
        suspected = "insufficient funds"
    elif any(k in q for k in ("reference data", "lei", "invalid bic", "err_ref")):
        suspected = "reference-data error"

    intent: IntentType
    if any(k in q for k in ("summary", "breakdown", "trend", "how many", "open breaks", "metrics")):
        intent = "analytics_summary"
    elif any(k in q for k in ("procedure", "escalation", "sla", "runbook", "policy")) and not extracted_ref:
        intent = "general_sop"
    elif "cutoff" in q or "holiday" in q:
        intent = "check_cutoff" if not extracted_ref else "triage_break"
    elif "ssi" in q and any(k in q for k in ("inspect", "show", "active", "version")):
        intent = "inspect_ssi"
    elif extracted_ref:
        intent = "triage_break"
    else:
        intent = "general_sop"

    return ParsedIntent(
        intent=intent,
        extracted_ref=extracted_ref,
        suspected_break_class=suspected,
    )


def parse_query_intent(
    query: str,
    *,
    use_llm: bool = True,
    router: Any | None = None,
) -> tuple[ParsedIntent, Literal["litellm", "fallback"], str]:
    """Routes query parsing through LiteLLM ('rovo-parser' -> Gemini fallback -> deterministic fallback)."""
    if not use_llm:
        return _fallback_parse_intent(query), "fallback", "deterministic-fallback"

    try:
        llm_res = call_llm(
            "rovo-parser",
            messages=[
                {"role": "system", "content": PARSER_SYSTEM_PROMPT},
                {"role": "user", "content": query},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "parsed_intent",
                    "strict": True,
                    "schema": PARSED_INTENT_JSON_SCHEMA,
                },
            },
            temperature=0.0,
            max_tokens=400,
            reasoning_effort="low",
            router=router,
        )
        return ParsedIntent.model_validate_json(llm_res.content), "litellm", llm_res.served_model
    except Exception:
        return _fallback_parse_intent(query), "fallback", "deterministic-fallback"


def parse_and_resolve(
    query: str,
    explicit_ref: str | None = None,
    *,
    use_llm: bool = True,
    router: Any | None = None,
) -> QueryAnalysis:
    """Runs deterministic SQL resolution first, then LiteLLM intent parsing, verifying any LLM-extracted ref."""
    resolution = resolve_from_query(query, explicit_ref=explicit_ref)
    parsed, mode, served_model = parse_query_intent(query, use_llm=use_llm, router=router)

    if resolution.trade_id is None and parsed.extracted_ref:
        resolution = resolve_trade_ref(parsed.extracted_ref)

    return QueryAnalysis(
        parsed_intent=parsed,
        resolution=resolution,
        parser_mode=mode,
        served_model=served_model,
    )