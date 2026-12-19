import asyncio
from datetime import date, datetime, time, timedelta, timezone

from fx_stp_api.sql_retriever import fetch_trade_facts
from fx_stp_api.temporal_rescorer import (
    compute_recency_multiplier,
    compute_settlement_urgency,
    rescore_incidents,
    rescore_retrieval_bundle,
    rescore_runbooks,
)
from fx_stp_api.vector_retriever import RetrievedChunk, retrieve_evidence


def test_recency_decay_promotes_fresh_incident_without_letting_irrelevant_doc_win() -> None:
    ref = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)

    # Exact half-life math check (0d -> 1.0, 90d -> 0.75)
    assert compute_recency_multiplier(0.0, half_life_days=90.0, min_weight=0.50) == 1.0
    assert compute_recency_multiplier(90.0, half_life_days=90.0, min_weight=0.50) == 0.75

    stale_relevant = RetrievedChunk(
        source_id="INC-OLD",
        source_type="incident",
        score=0.82,
        title="Old SSI mismatch",
        content="Resolved a year ago.",
        timestamp_utc=(ref - timedelta(days=365)).isoformat(),
    )
    fresh_relevant = RetrievedChunk(
        source_id="INC-FRESH",
        source_type="incident",
        score=0.78,
        title="Recent SSI mismatch",
        content="Resolved 5 days ago.",
        timestamp_utc=(ref - timedelta(days=5)).isoformat(),
    )
    fresh_irrelevant = RetrievedChunk(
        source_id="INC-NOISE",
        source_type="incident",
        score=0.20,
        title="Unrelated recent ticket",
        content="Resolved yesterday.",
        timestamp_utc=(ref - timedelta(days=1)).isoformat(),
    )

    ranked = rescore_incidents(
        [stale_relevant, fresh_relevant, fresh_irrelevant],
        reference_time_utc=ref,
    )

    # Fresh relevant overtakes stale relevant, but bounded floor keeps noise last
    assert [item.chunk.source_id for item in ranked] == [
        "INC-FRESH",
        "INC-OLD",
        "INC-NOISE",
    ]


def test_missing_or_corrupt_timestamps_degrade_safely() -> None:
    ref = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
    missing_ts = RetrievedChunk(
        source_id="INC-MISSING",
        source_type="incident",
        score=0.60,
        title="No timestamp",
        content="Legacy ticket.",
        timestamp_utc=None,
    )
    bad_ts = RetrievedChunk(
        source_id="INC-BAD",
        source_type="incident",
        score=0.50,
        title="Corrupt timestamp",
        content="Bad date string.",
        timestamp_utc="not-a-real-date",
    )

    ranked = rescore_incidents([missing_ts, bad_ts], reference_time_utc=ref)
    assert len(ranked) == 2
    assert all(item.age_days is None for item in ranked)
    assert all(item.temporal_multiplier == 0.75 for item in ranked)


def test_settlement_urgency_tiers_holiday_and_runbook_boosting() -> None:
    facts = fetch_trade_facts("TRD-2026-0076")
    assert facts is not None

    val_date = date.fromisoformat(facts.trade.value_date[:10])
    earliest_cutoff_dt = min(
        datetime.combine(val_date, time.fromisoformat(r.cutoff_time_utc), tzinfo=timezone.utc)
        for r in facts.cutoff_rules
    )

    normal = compute_settlement_urgency(
        facts, reference_time_utc=earliest_cutoff_dt - timedelta(minutes=240)
    )
    elevated = compute_settlement_urgency(
        facts, reference_time_utc=earliest_cutoff_dt - timedelta(minutes=120)
    )
    critical_near = compute_settlement_urgency(
        facts, reference_time_utc=earliest_cutoff_dt - timedelta(minutes=30)
    )
    critical_missed = compute_settlement_urgency(
        facts, reference_time_utc=earliest_cutoff_dt + timedelta(minutes=15)
    )

    assert normal.urgency_tier == "NORMAL"
    assert elevated.urgency_tier == "ELEVATED"
    assert critical_near.urgency_tier == "CRITICAL"
    assert critical_missed.urgency_tier == "CRITICAL"
    assert critical_missed.minutes_to_cutoff == -15

    # Holiday impact overrides normal lead time and forces CRITICAL
    holiday_facts = facts.model_copy(
        update={
            "cutoff_rules": [
                facts.cutoff_rules[0].model_copy(
                    update={"hits_value_date_holiday": True, "holiday_name": "Veterans Day"}
                )
            ]
        }
    )
    holiday_urgency = compute_settlement_urgency(
        holiday_facts, reference_time_utc=earliest_cutoff_dt - timedelta(minutes=300)
    )
    assert holiday_urgency.urgency_tier == "CRITICAL"
    assert holiday_urgency.holiday_impacted is True

    # Under CRITICAL urgency, an escalation section slightly behind a definition section moves to #1
    sec_def = RetrievedChunk(
        source_id="RB-001#sec-1",
        source_type="runbook",
        score=0.75,
        title="1. Break Definition & Detection",
        content="Definition text.",
    )
    sec_esc = RetrievedChunk(
        source_id="RB-001#sec-4",
        source_type="runbook",
        score=0.70,
        title="4. Escalation & SLA Matrix",
        content="Escalate immediately.",
    )
    rescored = rescore_runbooks([sec_def, sec_esc], critical_near)
    assert rescored[0].chunk.source_id == "RB-001#sec-4"
    assert rescored[0].temporal_multiplier == 1.20


def test_live_retrieval_bundle_rescoring_integration() -> None:
    bundle = asyncio.run(
        retrieve_evidence(
            "Why did CPTY30000076 fail with an expired BIC?",
            intent="triage_break",
            trade_id="TRD-2026-0076",
            top_k=4,
        )
    )
    assert bundle.trade_facts is not None

    val_date = date.fromisoformat(bundle.trade_facts.trade.value_date[:10])
    near_cutoff = datetime.combine(val_date, time(14, 30), tzinfo=timezone.utc)

    rescored = rescore_retrieval_bundle(bundle, reference_time_utc=near_cutoff)
    assert rescored.settlement_urgency.urgency_tier in ("CRITICAL", "ELEVATED", "NORMAL")
    assert len(rescored.runbooks) >= 2
    assert len(rescored.incidents) >= 2

    # Verify strict descending order after temporal re-scoring
    rb_scores = [r.final_score for r in rescored.runbooks]
    inc_scores = [i.final_score for i in rescored.incidents]
    assert rb_scores == sorted(rb_scores, reverse=True)
    assert inc_scores == sorted(inc_scores, reverse=True)