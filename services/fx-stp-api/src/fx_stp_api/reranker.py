import math
from collections.abc import Callable
from functools import lru_cache
from typing import Literal

from fastembed.rerank.cross_encoder import TextCrossEncoder
from pydantic import BaseModel, ConfigDict, Field

from fx_stp_api.sql_retriever import TradeFacts
from fx_stp_api.temporal_rescorer import RescoredBundle, ScoredChunk, SettlementUrgency
from fx_stp_api.vector_retriever import RetrievedChunk

DEFAULT_RERANKER_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"

ScorerFn = Callable[[str, list[str]], list[float]]


class RerankedChunk(BaseModel):
    """Final ranked chunk ready for Step 18C (Context Builder) with full scoring provenance."""

    model_config = ConfigDict(extra="forbid")

    chunk: RetrievedChunk
    temporal_score: float
    temporal_multiplier: float
    cross_encoder_logit: float | None = None
    cross_encoder_prob: float | None = None
    combined_score: float
    rerank_mode: Literal["cross_encoder", "fallback_temporal"]


class RerankedBundle(BaseModel):
    """Output of Step 18B: precision-ranked and pruned evidence ready for prompt packing."""

    model_config = ConfigDict(extra="forbid")

    settlement_urgency: SettlementUrgency
    runbooks: list[RerankedChunk] = Field(default_factory=list)
    incidents: list[RerankedChunk] = Field(default_factory=list)
    rerank_mode: Literal["cross_encoder", "fallback_temporal"]
    model_name: str

    def allowed_citation_ids(self, trade_facts: TradeFacts | None = None) -> set[str]:
        """Exact post-pruning citation allow-list for Gate 3 verification."""
        ids: set[str] = set()
        if trade_facts is not None:
            ids.update(trade_facts.citation_ids())
        ids.update(item.chunk.source_id for item in self.runbooks)
        ids.update(item.chunk.source_id for item in self.incidents)
        return ids


def sigmoid(logit: float) -> float:
    """Maps unbounded cross-encoder logits into (0, 1) without math overflow."""
    clamped = max(-50.0, min(50.0, float(logit)))
    return 1.0 / (1.0 + math.exp(-clamped))


@lru_cache(maxsize=1)
def _get_cross_encoder(model_name: str = DEFAULT_RERANKER_MODEL) -> TextCrossEncoder:
    return TextCrossEncoder(model_name=model_name)


def _score_with_fastembed(
    query: str,
    documents: list[str],
    *,
    model_name: str = DEFAULT_RERANKER_MODEL,
) -> list[float]:
    encoder = _get_cross_encoder(model_name)
    return [float(score) for score in encoder.rerank(query, documents)]


def _format_candidate_text(item: ScoredChunk) -> str:
    """Combines title and body so the cross-encoder attends to section headers as well as text."""
    title = item.chunk.title.strip()
    content = item.chunk.content.strip()
    if title and content and not content.startswith(title):
        return f"{title}\n{content}"
    return content or title


def rerank_scored_chunks(
    query: str,
    candidates: list[ScoredChunk],
    *,
    top_k: int = 3,
    model_name: str = DEFAULT_RERANKER_MODEL,
    scorer_fn: ScorerFn | None = None,
) -> tuple[list[RerankedChunk], Literal["cross_encoder", "fallback_temporal"]]:
    """Re-ranks Stage 1 + 18A candidates with a cross-encoder while preserving temporal weights."""
    if not candidates or top_k <= 0:
        return [], "cross_encoder"

    docs = [_format_candidate_text(item) for item in candidates]

    try:
        raw_logits = (
            scorer_fn(query, docs)
            if scorer_fn is not None
            else _score_with_fastembed(query, docs, model_name=model_name)
        )
        if len(raw_logits) != len(candidates):
            raise ValueError(
                f"Expected {len(candidates)} reranker scores, got {len(raw_logits)}"
            )
    except Exception:
        # Graceful degradation: keep Step 18A temporal ranking intact
        fallback = [
            RerankedChunk(
                chunk=item.chunk,
                temporal_score=item.final_score,
                temporal_multiplier=item.temporal_multiplier,
                cross_encoder_logit=None,
                cross_encoder_prob=None,
                combined_score=item.final_score,
                rerank_mode="fallback_temporal",
            )
            for item in candidates[:top_k]
        ]
        return fallback, "fallback_temporal"

    reranked: list[RerankedChunk] = []
    for item, logit in zip(candidates, raw_logits, strict=True):
        prob = sigmoid(logit)
        combined = round(prob * item.temporal_multiplier, 6)
        reranked.append(
            RerankedChunk(
                chunk=item.chunk,
                temporal_score=item.final_score,
                temporal_multiplier=item.temporal_multiplier,
                cross_encoder_logit=round(float(logit), 4),
                cross_encoder_prob=round(prob, 6),
                combined_score=combined,
                rerank_mode="cross_encoder",
            )
        )

    reranked.sort(key=lambda r: (r.combined_score, r.temporal_score), reverse=True)
    return reranked[:top_k], "cross_encoder"


def rerank_rescored_bundle(
    query: str,
    rescored: RescoredBundle,
    *,
    top_k_runbooks: int = 3,
    top_k_incidents: int = 3,
    model_name: str = DEFAULT_RERANKER_MODEL,
    scorer_fn: ScorerFn | None = None,
) -> RerankedBundle:
    """Step 18B entry point: re-ranks and prunes runbooks and historical incidents separately."""
    runbooks, rb_mode = rerank_scored_chunks(
        query,
        rescored.runbooks,
        top_k=top_k_runbooks,
        model_name=model_name,
        scorer_fn=scorer_fn,
    )
    incidents, inc_mode = rerank_scored_chunks(
        query,
        rescored.incidents,
        top_k=top_k_incidents,
        model_name=model_name,
        scorer_fn=scorer_fn,
    )

    overall_mode: Literal["cross_encoder", "fallback_temporal"] = (
        "fallback_temporal"
        if (rb_mode == "fallback_temporal" or inc_mode == "fallback_temporal")
        else "cross_encoder"
    )

    return RerankedBundle(
        settlement_urgency=rescored.settlement_urgency,
        runbooks=runbooks,
        incidents=incidents,
        rerank_mode=overall_mode,
        model_name=model_name,
    )