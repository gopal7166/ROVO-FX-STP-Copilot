from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

BreakClass = Literal[
    "SSI mismatch",
    "cutoff miss",
    "confirmation mismatch",
    "insufficient funds",
    "reference-data error",
]

UserRole = Literal["analyst", "supervisor", "auditor"]

IntentType = Literal[
    "triage_break",
    "inspect_ssi",
    "check_cutoff",
    "analytics_summary",
    "general_sop",
]


class TriageRequest(BaseModel):
    """API boundary: incoming request from Ops Console or caller."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=3, max_length=2000)
    trade_ref: str | None = Field(default=None, max_length=128)
    analyst_id: str = Field(default="analyst_01", min_length=2, max_length=128)
    analyst_role: UserRole = "analyst"


class InjectionCheckResult(BaseModel):
    """Gate 1 & Gate 2 contract: output of direct/indirect prompt-injection screening."""

    model_config = ConfigDict(extra="forbid")

    is_suspicious: bool
    risk_score: float = Field(ge=0.0, le=1.0)
    matched_rules: list[str] = Field(default_factory=list)
    source: Literal["user_input", "retrieved_context"]


class ParsedIntent(BaseModel):
    """Step 16 contract: fast structured extraction from Groq."""

    model_config = ConfigDict(extra="forbid")

    intent: IntentType
    extracted_ref: str | None = None
    suspected_break_class: BreakClass | None = None


class Citation(BaseModel):
    """Single verifiable evidence pointer inside an LLM diagnosis."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=2, max_length=128)
    source_type: Literal["runbook", "incident", "sql_record"]
    excerpt: str = Field(min_length=5, max_length=300)


class TriageDiagnosis(BaseModel):
    """Step 19 + Gate 3 contract: LLM synthesis output verified by deterministic guardrails."""

    model_config = ConfigDict(extra="forbid")

    break_class: BreakClass
    root_cause_summary: str = Field(min_length=10, max_length=1500)
    resolution_steps: list[str] = Field(min_length=1, max_length=6)
    escalation_owner: str = Field(min_length=2, max_length=128)
    sla_deadline: str = Field(min_length=2, max_length=128)
    confidence_score: float = Field(ge=0.0, le=1.0)
    citations: list[Citation] = Field(default_factory=list)
    requires_manual_escalation: bool = False
    guardrail_warnings: list[str] = Field(default_factory=list)


class TriageResponse(BaseModel):
    """Final API boundary: combines system-owned metadata with the verified diagnosis."""

    audit_id: str
    trade_id: str | None
    redacted_query: str
    redacted_entities: list[str] = Field(default_factory=list)
    diagnosis: TriageDiagnosis
    cached: bool = False
    latency_ms: int = Field(ge=0)


class AuditFeedbackRequest(BaseModel):
    """Human-in-the-loop sign-off payload from Ops Console."""

    model_config = ConfigDict(extra="forbid")

    confirmed: bool
    feedback: str | None = Field(default=None, max_length=1000)