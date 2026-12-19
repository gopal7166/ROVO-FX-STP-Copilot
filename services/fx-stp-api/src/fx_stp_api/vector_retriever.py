import asyncio
from functools import lru_cache
from typing import Any, Literal

from fastembed import SparseTextEmbedding
from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field
from qdrant_client import QdrantClient, models

from fx_stp_api.sql_retriever import (
    DeskAnalytics,
    TradeFacts,
    fetch_desk_analytics,
    fetch_trade_facts,
)
from rovo_shared.config import settings
from rovo_shared.schemas import BreakClass, IntentType

RUNBOOKS_COLLECTION = "rovo_runbooks"
INCIDENTS_COLLECTION = "rovo_incidents"


class RetrievedChunk(BaseModel):
    """Normalized vector search candidate passed into Step 18 (Re-scoring & Re-ranking)."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    source_type: Literal["runbook", "incident"]
    score: float
    title: str
    content: str
    break_class: str | None = None
    currency_pair: str | None = None
    counterparty_lei: str | None = None
    timestamp_utc: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetrievalBundle(BaseModel):
    """Unified output of Step 17 (SQL + DuckDB + Qdrant Runbooks + Qdrant Incidents)."""

    model_config = ConfigDict(extra="forbid")

    search_query: str
    trade_facts: TradeFacts | None = None
    desk_analytics: DeskAnalytics | None = None
    runbooks: list[RetrievedChunk] = Field(default_factory=list)
    incidents: list[RetrievedChunk] = Field(default_factory=list)
    incident_filter_mode: Literal["strict", "relaxed", "unfiltered"] = "unfiltered"

    def allowed_citation_ids(self) -> set[str]:
        """Exact set of authoritative IDs retrieved in this request for Gate 3 verification."""
        ids: set[str] = set()
        if self.trade_facts is not None:
            ids.update(self.trade_facts.citation_ids())
        ids.update(chunk.source_id for chunk in self.runbooks)
        ids.update(chunk.source_id for chunk in self.incidents)
        return ids


@lru_cache(maxsize=1)
def _get_qdrant_client() -> QdrantClient:
    url = getattr(settings, "qdrant_url", None)
    if url:
        return QdrantClient(url=url, timeout=15)
    host = getattr(settings, "qdrant_host", "localhost")
    port = int(getattr(settings, "qdrant_port", 6333))
    return QdrantClient(host=host, port=port, timeout=15)


@lru_cache(maxsize=1)
def _get_genai_client() -> genai.Client:
    return genai.Client(api_key=settings.google_api_key)


@lru_cache(maxsize=1)
def _get_sparse_model() -> SparseTextEmbedding:
    return SparseTextEmbedding(model_name="Qdrant/bm25")


def _embed_dense_query(query: str) -> list[float]:
    client = _get_genai_client()
    resp = client.models.embed_content(
        model=settings.gemini_embed_model,
        contents=query,
        config=types.EmbedContentConfig(task_type="RETRIEVAL_QUERY"),
    )
    return list(resp.embeddings[0].values)


def _embed_sparse_query(query: str) -> tuple[list[int], list[float]]:
    model = _get_sparse_model()
    emb = next(iter(model.query_embed(query)))
    return [int(i) for i in emb.indices], [float(v) for v in emb.values]


def build_enriched_search_query(
    user_query: str,
    trade_facts: TradeFacts | None,
    suspected_break_class: BreakClass | None,
) -> str:
    """Combines analyst query with deterministic SQL error signals for stronger dense + BM25 recall."""
    parts = [user_query.strip()]
    if trade_facts is not None:
        parts.append(trade_facts.trade.currency_pair)
        for brk in trade_facts.breaks:
            parts.extend([brk.break_class, brk.error_code, brk.error_message])
        if trade_facts.swift_diff.tag_57a_match is False:
            parts.append("MT300 :57A: correspondent BIC mismatch")
        if trade_facts.swift_diff.tag_36_rate_match is False:
            parts.append("MT300 :36: execution rate confirmation mismatch")
    elif suspected_break_class:
        parts.append(suspected_break_class)

    return " | ".join(p for p in parts if p)


def _build_filter(conditions: dict[str, str | None]) -> models.Filter | None:
    must = [
        models.FieldCondition(key=key, match=models.MatchValue(value=val))
        for key, val in conditions.items()
        if val
    ]
    return models.Filter(must=must) if must else None


def _point_to_chunk(
    point: Any,
    source_type: Literal["runbook", "incident"],
) -> RetrievedChunk:
    payload = dict(point.payload or {})

    if source_type == "runbook":
        source_id = str(
            payload.get("chunk_id")
            or payload.get("citation_id")
            or payload.get("section_id")
            or point.id
        )
        title = str(
            payload.get("section_heading")
            or payload.get("heading")
            or payload.get("section_title")
            or payload.get("title")
            or source_id
        )
    else:
        source_id = str(
            payload.get("incident_id")
            or payload.get("citation_id")
            or payload.get("ticket_id")
            or point.id
        )
        title = str(
            payload.get("title")
            or payload.get("summary")
            or f"{source_id} ({payload.get('break_class', 'incident')})"
        )

    content = str(
        payload.get("text")
        or payload.get("content")
        or payload.get("chunk_text")
        or payload.get("resolution_summary")
        or payload.get("body")
        or ""
    )

    timestamp = (
        payload.get("resolved_at_utc")
        or payload.get("closed_at_utc")
        or payload.get("created_at_utc")
        or payload.get("detected_at_utc")
    )

    return RetrievedChunk(
        source_id=source_id,
        source_type=source_type,
        score=round(float(point.score), 6),
        title=title,
        content=content,
        break_class=payload.get("break_class"),
        currency_pair=payload.get("currency_pair"),
        counterparty_lei=payload.get("counterparty_lei"),
        timestamp_utc=str(timestamp) if timestamp else None,
        metadata=payload,
    )


def _hybrid_rrf_query(
    collection_name: str,
    dense_vec: list[float],
    sparse_indices: list[int],
    sparse_values: list[float],
    *,
    source_type: Literal["runbook", "incident"],
    query_filter: models.Filter | None = None,
    top_k: int = 5,
    prefetch_limit: int = 12,
) -> list[RetrievedChunk]:
    client = _get_qdrant_client()
    response = client.query_points(
        collection_name=collection_name,
        prefetch=[
            models.Prefetch(
                query=dense_vec,
                using="dense",
                limit=prefetch_limit,
                filter=query_filter,
            ),
            models.Prefetch(
                query=models.SparseVector(indices=sparse_indices, values=sparse_values),
                using="sparse",
                limit=prefetch_limit,
                filter=query_filter,
            ),
        ],
        query=models.FusionQuery(fusion=models.Fusion.RRF),
        limit=top_k,
        with_payload=True,
    )
    return [_point_to_chunk(pt, source_type) for pt in response.points]


def search_runbooks_hybrid(
    dense_vec: list[float],
    sparse_indices: list[int],
    sparse_values: list[float],
    *,
    break_class: str | None = None,
    top_k: int = 5,
) -> list[RetrievedChunk]:
    """Searches rovo_runbooks with RRF, relaxing break_class filter if needed."""
    strict_filter = _build_filter({"break_class": break_class})
    hits = _hybrid_rrf_query(
        RUNBOOKS_COLLECTION,
        dense_vec,
        sparse_indices,
        sparse_values,
        source_type="runbook",
        query_filter=strict_filter,
        top_k=top_k,
    )
    if hits or strict_filter is None:
        return hits

    return _hybrid_rrf_query(
        RUNBOOKS_COLLECTION,
        dense_vec,
        sparse_indices,
        sparse_values,
        source_type="runbook",
        query_filter=None,
        top_k=top_k,
    )


def search_incidents_hybrid(
    dense_vec: list[float],
    sparse_indices: list[int],
    sparse_values: list[float],
    *,
    break_class: str | None = None,
    currency_pair: str | None = None,
    top_k: int = 5,
    min_strict_hits: int = 2,
) -> tuple[list[RetrievedChunk], Literal["strict", "relaxed", "unfiltered"]]:
    """Progressive filter relaxation: (break_class + pair) -> (break_class) -> unfiltered."""
    if break_class and currency_pair:
        strict_hits = _hybrid_rrf_query(
            INCIDENTS_COLLECTION,
            dense_vec,
            sparse_indices,
            sparse_values,
            source_type="incident",
            query_filter=_build_filter(
                {"break_class": break_class, "currency_pair": currency_pair}
            ),
            top_k=top_k,
        )
        if len(strict_hits) >= min_strict_hits:
            return strict_hits, "strict"

    if break_class:
        relaxed_hits = _hybrid_rrf_query(
            INCIDENTS_COLLECTION,
            dense_vec,
            sparse_indices,
            sparse_values,
            source_type="incident",
            query_filter=_build_filter({"break_class": break_class}),
            top_k=top_k,
        )
        if relaxed_hits:
            return relaxed_hits, "relaxed"

    unfiltered_hits = _hybrid_rrf_query(
        INCIDENTS_COLLECTION,
        dense_vec,
        sparse_indices,
        sparse_values,
        source_type="incident",
        query_filter=None,
        top_k=top_k,
    )
    return unfiltered_hits, "unfiltered"


async def retrieve_evidence(
    user_query: str,
    *,
    intent: IntentType,
    trade_id: str | None = None,
    suspected_break_class: BreakClass | None = None,
    top_k: int = 5,
) -> RetrievalBundle:
    """Orchestrates SQL/DuckDB + parallel dense/sparse embedding + parallel Qdrant RRF retrieval."""
    trade_facts: TradeFacts | None = None
    desk_analytics: DeskAnalytics | None = None

    # Stage 1: Fetch structured facts (and desk analytics if requested) without blocking event loop
    structured_tasks: list[Any] = []
    if trade_id:
        structured_tasks.append(asyncio.to_thread(fetch_trade_facts, trade_id))
    if intent == "analytics_summary":
        structured_tasks.append(asyncio.to_thread(fetch_desk_analytics))

    if structured_tasks:
        results = await asyncio.gather(*structured_tasks)
        idx = 0
        if trade_id:
            trade_facts = results[idx]
            idx += 1
        if intent == "analytics_summary":
            desk_analytics = results[idx]

    effective_break_class: str | None = (
        trade_facts.breaks[0].break_class
        if (trade_facts and trade_facts.breaks)
        else suspected_break_class
    )
    currency_pair: str | None = trade_facts.trade.currency_pair if trade_facts else None

    search_query = build_enriched_search_query(
        user_query,
        trade_facts,
        suspected_break_class,
    )

    # Stage 2: Compute dense + sparse query vectors once in parallel
    dense_vec, (sparse_indices, sparse_values) = await asyncio.gather(
        asyncio.to_thread(_embed_dense_query, search_query),
        asyncio.to_thread(_embed_sparse_query, search_query),
    )

    # Stage 3: Fan out Qdrant runbook RRF and historical incident similarity in parallel
    runbooks, (incidents, filter_mode) = await asyncio.gather(
        asyncio.to_thread(
            search_runbooks_hybrid,
            dense_vec,
            sparse_indices,
            sparse_values,
            break_class=effective_break_class,
            top_k=top_k,
        ),
        asyncio.to_thread(
            search_incidents_hybrid,
            dense_vec,
            sparse_indices,
            sparse_values,
            break_class=effective_break_class,
            currency_pair=currency_pair,
            top_k=top_k,
        ),
    )

    return RetrievalBundle(
        search_query=search_query,
        trade_facts=trade_facts,
        desk_analytics=desk_analytics,
        runbooks=runbooks,
        incidents=incidents,
        incident_filter_mode=filter_mode,
    )