import math
from datetime import date, datetime, time, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from fx_stp_api.sql_retriever import TradeFacts
from fx_stp_api.vector_retriever import RetrievalBundle, RetrievedChunk

URGENT_SECTION_MARKERS: tuple[str, ...] = (
    "escalation",
    "immediate",
    "triage",
    "resolution",
    "remediation",
    "cutoff",
    "sla",
    "#sec-2",
    "#sec-3",
    "#sec-4",
)


class SettlementUrgency(BaseModel):
    """Time-to-cutoff and holiday-collision assessment for a trade."""

    model_config = ConfigDict(extra="forbid")

    urgency_tier: Literal["CRITICAL", "ELEVATED", "NORMAL", "UNKNOWN"]
    earliest_cutoff_utc: str | None = None
    earliest_cutoff_currency: str | None = None
    minutes_to_cutoff: int | None = None
    holiday_impacted: bool = False
    reason: str


class ScoredChunk(BaseModel):
    """Retrieved chunk enriched with transparent temporal re-scoring audit fields."""

    model_config = ConfigDict(extra="forbid")

    chunk: RetrievedChunk
    base_score: float
    temporal_multiplier: float
    final_score: float
    age_days: float | None = None
    boost_reason: str


class RescoredBundle(BaseModel):
    """Output of Step 18A passed into Step 18B (Cross-Encoder Re-ranker)."""

    model_config = ConfigDict(extra="forbid")

    settlement_urgency: SettlementUrgency
    runbooks: list[ScoredChunk] = Field(default_factory=list)
    incidents: list[ScoredChunk] = Field(default_factory=list)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_utc_datetime(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        return _ensure_utc(datetime.fromisoformat(cleaned))
    except ValueError:
        return None


def _extract_chunk_timestamp(chunk: RetrievedChunk) -> datetime | None:
    candidates = [
        chunk.timestamp_utc,
        chunk.metadata.get("resolved_at_utc"),
        chunk.metadata.get("closed_at_utc"),
        chunk.metadata.get("created_at_utc"),
        chunk.metadata.get("detected_at_utc"),
        chunk.metadata.get("resolved_at"),
        chunk.metadata.get("closed_at"),
    ]
    for raw in candidates:
        if isinstance(raw, str):
            parsed = _parse_utc_datetime(raw)
            if parsed is not None:
                return parsed
    return None


def compute_recency_multiplier(
    age_days: float,
    *,
    half_life_days: float = 90.0,
    min_weight: float = 0.50,
) -> float:
    """Bounded exponential half-life decay in [min_weight, 1.0]."""
    clamped_age = max(0.0, age_days)
    decay = math.exp(-math.log(2.0) * clamped_age / half_life_days)
    return round(min_weight + (1.0 - min_weight) * decay, 4)


def compute_settlement_urgency(
    trade_facts: TradeFacts | None,
    *,
    reference_time_utc: datetime | None = None,
) -> SettlementUrgency:
    """Computes settlement-window urgency from value_date, currency cutoffs, and holiday rules."""
    if trade_facts is None or not trade_facts.cutoff_rules:
        return SettlementUrgency(
            urgency_tier="UNKNOWN",
            reason="No trade-specific cutoff rules available.",
        )

    ref_dt = _ensure_utc(reference_time_utc or datetime.now(timezone.utc))
    val_date = date.fromisoformat(trade_facts.trade.value_date[:10])

    earliest_dt: datetime | None = None
    earliest_ccy: str | None = None
    holiday_names: list[str] = []

    for rule in trade_facts.cutoff_rules:
        if rule.hits_value_date_holiday:
            label = rule.holiday_name or f"{rule.currency} market holiday"
            holiday_names.append(f"{rule.currency}: {label}")

        cutoff_t = time.fromisoformat(rule.cutoff_time_utc)
        cutoff_dt = datetime.combine(val_date, cutoff_t, tzinfo=timezone.utc)
        if earliest_dt is None or cutoff_dt < earliest_dt:
            earliest_dt = cutoff_dt
            earliest_ccy = rule.currency

    assert earliest_dt is not None
    minutes_left = int((earliest_dt - ref_dt).total_seconds() // 60)

    if holiday_names:
        return SettlementUrgency(
            urgency_tier="CRITICAL",
            earliest_cutoff_utc=earliest_dt.isoformat(),
            earliest_cutoff_currency=earliest_ccy,
            minutes_to_cutoff=minutes_left,
            holiday_impacted=True,
            reason=f"Value date hits market holiday ({'; '.join(holiday_names)}).",
        )

    if minutes_left < 0:
        return SettlementUrgency(
            urgency_tier="CRITICAL",
            earliest_cutoff_utc=earliest_dt.isoformat(),
            earliest_cutoff_currency=earliest_ccy,
            minutes_to_cutoff=minutes_left,
            holiday_impacted=False,
            reason=f"{earliest_ccy} settlement cutoff passed {abs(minutes_left)} minutes ago.",
        )

    if minutes_left <= 60:
        return SettlementUrgency(
            urgency_tier="CRITICAL",
            earliest_cutoff_utc=earliest_dt.isoformat(),
            earliest_cutoff_currency=earliest_ccy,
            minutes_to_cutoff=minutes_left,
            holiday_impacted=False,
            reason=f"Only {minutes_left} minutes remaining before {earliest_ccy} cutoff.",
        )

    if minutes_left <= 180:
        return SettlementUrgency(
            urgency_tier="ELEVATED",
            earliest_cutoff_utc=earliest_dt.isoformat(),
            earliest_cutoff_currency=earliest_ccy,
            minutes_to_cutoff=minutes_left,
            holiday_impacted=False,
            reason=f"{minutes_left} minutes remaining before {earliest_ccy} cutoff.",
        )

    return SettlementUrgency(
        urgency_tier="NORMAL",
        earliest_cutoff_utc=earliest_dt.isoformat(),
        earliest_cutoff_currency=earliest_ccy,
        minutes_to_cutoff=minutes_left,
        holiday_impacted=False,
        reason=f"{minutes_left} minutes remaining before {earliest_ccy} cutoff.",
    )


def rescore_incidents(
    incidents: list[RetrievedChunk],
    *,
    reference_time_utc: datetime | None = None,
    half_life_days: float = 90.0,
    min_weight: float = 0.50,
    missing_ts_weight: float = 0.75,
) -> list[ScoredChunk]:
    """Applies bounded exponential recency decay to historical incident candidates."""
    ref_dt = _ensure_utc(reference_time_utc or datetime.now(timezone.utc))
    scored: list[ScoredChunk] = []

    for chunk in incidents:
        ts = _extract_chunk_timestamp(chunk)
        if ts is None:
            mult = missing_ts_weight
            age_days = None
            reason = f"Missing/unparseable timestamp; neutral recency weight ({mult:.2f}x)."
        else:
            raw_age = (ref_dt - ts).total_seconds() / 86400.0
            age_days = round(max(0.0, raw_age), 2)
            mult = compute_recency_multiplier(
                age_days,
                half_life_days=half_life_days,
                min_weight=min_weight,
            )
            reason = f"Incident age {age_days:.1f}d -> {mult:.2f}x recency decay (H={half_life_days:.0f}d)."

        scored.append(
            ScoredChunk(
                chunk=chunk,
                base_score=chunk.score,
                temporal_multiplier=mult,
                final_score=round(chunk.score * mult, 6),
                age_days=age_days,
                boost_reason=reason,
            )
        )

    scored.sort(key=lambda item: (item.final_score, item.base_score), reverse=True)
    return scored


def rescore_runbooks(
    runbooks: list[RetrievedChunk],
    urgency: SettlementUrgency,
) -> list[ScoredChunk]:
    """Boosts action/escalation runbook sections when the settlement window is tight or missed."""
    scored: list[ScoredChunk] = []

    for chunk in runbooks:
        haystack = f"{chunk.source_id} {chunk.title}".lower()
        is_action_section = any(marker in haystack for marker in URGENT_SECTION_MARKERS)

        if is_action_section and urgency.urgency_tier == "CRITICAL":
            mult = 1.20
            reason = "CRITICAL settlement window -> boosted action/escalation SOP section (1.20x)."
        elif is_action_section and urgency.urgency_tier == "ELEVATED":
            mult = 1.10
            reason = "ELEVATED settlement window -> boosted action/escalation SOP section (1.10x)."
        else:
            mult = 1.00
            reason = f"Standard SOP weight (1.00x; urgency={urgency.urgency_tier})."

        scored.append(
            ScoredChunk(
                chunk=chunk,
                base_score=chunk.score,
                temporal_multiplier=mult,
                final_score=round(chunk.score * mult, 6),
                age_days=None,
                boost_reason=reason,
            )
        )

    scored.sort(key=lambda item: (item.final_score, item.base_score), reverse=True)
    return scored


def rescore_retrieval_bundle(
    bundle: RetrievalBundle,
    *,
    reference_time_utc: datetime | None = None,
    half_life_days: float = 90.0,
) -> RescoredBundle:
    """Step 18A entry point: computes settlement urgency and temporally re-scores retrieved chunks."""
    urgency = compute_settlement_urgency(
        bundle.trade_facts,
        reference_time_utc=reference_time_utc,
    )
    return RescoredBundle(
        settlement_urgency=urgency,
        runbooks=rescore_runbooks(bundle.runbooks, urgency),
        incidents=rescore_incidents(
            bundle.incidents,
            reference_time_utc=reference_time_utc,
            half_life_days=half_life_days,
        ),
    )