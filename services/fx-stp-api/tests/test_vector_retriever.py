import asyncio

from fx_stp_api.vector_retriever import (
    _embed_dense_query,
    _embed_sparse_query,
    retrieve_evidence,
    search_incidents_hybrid,
)


def test_retrieve_evidence_for_broken_trade_enriches_and_fans_out() -> None:
    # Deliberately give a vague user query with no error code to prove SQL enrichment works
    bundle = asyncio.run(
        retrieve_evidence(
            "Why did this trade break?",
            intent="triage_break",
            trade_id="TRD-2026-0076",
            top_k=4,
        )
    )

    assert bundle.trade_facts is not None
    assert "ERR_SSI_001" in bundle.search_query
    assert len(bundle.runbooks) >= 2
    assert bundle.runbooks[0].source_id.startswith("RB-001")
    assert all(r.break_class == "SSI mismatch" for r in bundle.runbooks)
    assert all(r.content for r in bundle.runbooks)

    assert len(bundle.incidents) >= 2
    assert all(i.source_id.startswith("INC-HIST-") for i in bundle.incidents)
    assert all(i.break_class == "SSI mismatch" for i in bundle.incidents)

    # Unified citation allow-list includes SQL, runbook, and incident IDs
    allowed = bundle.allowed_citation_ids()
    assert "TRD-2026-0076" in allowed
    assert bundle.runbooks[0].source_id in allowed
    assert bundle.incidents[0].source_id in allowed


def test_incident_search_relaxes_filter_when_currency_pair_has_no_matches() -> None:
    query = "SSI mismatch expired correspondent BIC ERR_SSI_001"
    dense = _embed_dense_query(query)
    sparse_idx, sparse_val = _embed_sparse_query(query)

    # NZD/ZAR does not exist in our dataset -> strict filter yields 0 -> MUST relax to break_class only
    hits, mode = search_incidents_hybrid(
        dense,
        sparse_idx,
        sparse_val,
        break_class="SSI mismatch",
        currency_pair="NZD/ZAR",
        top_k=3,
    )

    assert mode == "relaxed"
    assert len(hits) >= 2
    assert all(h.break_class == "SSI mismatch" for h in hits)


def test_retrieve_evidence_analytics_and_sop_without_trade_id() -> None:
    bundle = asyncio.run(
        retrieve_evidence(
            "Summarize all open FX breaks and remind me of the liquidity shortfall escalation SLA.",
            intent="analytics_summary",
            trade_id=None,
            suspected_break_class="insufficient funds",
            top_k=3,
        )
    )

    assert bundle.trade_facts is None
    assert bundle.desk_analytics is not None
    assert bundle.desk_analytics.total_breaks == 25
    assert len(bundle.runbooks) >= 1
    assert bundle.runbooks[0].break_class == "insufficient funds"