import asyncio
from datetime import date, datetime, time, timezone

from fx_stp_api.reranker import (
    rerank_rescored_bundle,
    rerank_scored_chunks,
    sigmoid,
)
from fx_stp_api.temporal_rescorer import ScoredChunk, rescore_retrieval_bundle
from fx_stp_api.vector_retriever import RetrievedChunk, retrieve_evidence


def _make_scored(
    source_id: str,
    title: str,
    content: str,
    *,
    base_score: float = 0.5,
    temporal_multiplier: float = 1.0,
) -> ScoredChunk:
    return ScoredChunk(
        chunk=RetrievedChunk(
            source_id=source_id,
            source_type="runbook",
            score=base_score,
            title=title,
            content=content,
        ),
        base_score=base_score,
        temporal_multiplier=temporal_multiplier,
        final_score=round(base_score * temporal_multiplier, 6),
        boost_reason="test fixture",
    )


def test_sigmoid_prevents_negative_logit_inversion_with_temporal_boost() -> None:
    # Extreme logits must never throw OverflowError
    assert 0.0 < sigmoid(-1000.0) < 1e-10
    assert 0.999999 < sigmoid(1000.0) <= 1.0

    # Even with identical negative logits (-2.0), the urgent chunk (1.20x) MUST score higher
    normal = _make_scored("RB-NORMAL", "Background", "General overview.", temporal_multiplier=1.00)
    urgent = _make_scored("RB-URGENT", "Escalation", "Urgent steps.", temporal_multiplier=1.20)

    ranked, mode = rerank_scored_chunks(
        "urgent cutoff escalation",
        [normal, urgent],
        top_k=2,
        scorer_fn=lambda _q, _docs: [-2.0, -2.0],
    )

    assert mode == "cross_encoder"
    assert ranked[0].chunk.source_id == "RB-URGENT"
    assert ranked[0].combined_score > ranked[1].combined_score


def test_live_cross_encoder_promotes_exact_match_and_prunes_distractor() -> None:
    distractor = _make_scored(
        "DOC-NOISE",
        "Office Cafeteria Menu",
        "Today's lunch menu includes pasta, soup, and seasonal salads.",
        base_score=0.95,  # Artificially high Stage 1 score to prove cross-encoder overrides it
    )
    tangential = _make_scored(
        "DOC-TANGENTIAL",
        "SWIFT MT300 Field Guide",
        "SWIFT MT300 confirmation messages include correspondent BIC routing details "
        "in field :57A: for foreign exchange settlement.",
        base_score=0.80,
    )
    exact_match = _make_scored(
        "DOC-EXACT",
        "SSI Mismatch Resolution",
        "When inbound MT300 field :57A: quotes an expired correspondent BIC (ERR_SSI_001), "
        "request an MT300 AMND quoting the active v2 SSI correspondent BIC.",
        base_score=0.60,
    )

    ranked, mode = rerank_scored_chunks(
        "Inbound MT300 field :57A: expired correspondent BIC ERR_SSI_001",
        [distractor, tangential, exact_match],
        top_k=2,
    )

    assert mode == "cross_encoder"
    assert len(ranked) == 2
    assert ranked[0].chunk.source_id == "DOC-EXACT"
    assert "DOC-NOISE" not in [r.chunk.source_id for r in ranked]
    assert ranked[0].cross_encoder_prob is not None
    assert ranked[0].cross_encoder_prob > ranked[1].cross_encoder_prob


def test_reranker_degrades_gracefully_on_model_error_and_empty_inputs() -> None:
    empty, mode = rerank_scored_chunks("any query", [], top_k=3)
    assert empty == []
    assert mode == "cross_encoder"

    first = _make_scored("RB-1", "First", "Content 1", base_score=0.90)
    second = _make_scored("RB-2", "Second", "Content 2", base_score=0.50)

    def _boom(_q: str, _docs: list[str]) -> list[float]:
        raise RuntimeError("Simulated ONNX runtime failure")

    fallback, fb_mode = rerank_scored_chunks("any query", [first, second], top_k=2, scorer_fn=_boom)

    assert fb_mode == "fallback_temporal"
    assert [r.chunk.source_id for r in fallback] == ["RB-1", "RB-2"]
    assert all(r.cross_encoder_logit is None for r in fallback)


def test_live_pipeline_17b_to_18a_to_18b_integration() -> None:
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

    assert reranked.rerank_mode == "cross_encoder"
    assert 1 <= len(reranked.runbooks) <= 3
    assert 1 <= len(reranked.incidents) <= 3
    assert reranked.runbooks[0].chunk.source_id.startswith("RB-001")

    # Verify strict descending order + post-pruning citation allow-list
    rb_scores = [r.combined_score for r in reranked.runbooks]
    inc_scores = [i.combined_score for i in reranked.incidents]
    assert rb_scores == sorted(rb_scores, reverse=True)
    assert inc_scores == sorted(inc_scores, reverse=True)

    allowed = reranked.allowed_citation_ids(bundle.trade_facts)
    assert "TRD-2026-0076" in allowed
    assert reranked.runbooks[0].chunk.source_id in allowed