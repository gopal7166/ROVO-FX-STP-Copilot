import re
import uuid
from pathlib import Path

import pyodbc
from fastembed import SparseTextEmbedding
from google import genai
from google.genai import types
from qdrant_client import QdrantClient, models

from rovo_shared.config import settings

RUNBOOKS_COLLECTION = "rovo_runbooks"
INCIDENTS_COLLECTION = "rovo_incidents"

FILENAME_TO_BREAK_CLASS = {
    "ssi_mismatch": "SSI mismatch",
    "cutoff_miss": "cutoff miss",
    "confirmation_mismatch": "confirmation mismatch",
    "insufficient_funds": "insufficient funds",
    "reference_data_error": "reference-data error",
}


def deterministic_uuid(key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"rovo:{key}"))


def embed_dense_batch(
    client: genai.Client,
    texts: list[str],
    task_type: str = "RETRIEVAL_DOCUMENT",
    batch_size: int = 20,
) -> list[list[float]]:
    vectors: list[list[float]] = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        resp = client.models.embed_content(
            model=settings.gemini_embed_model,
            contents=batch,
            config=types.EmbedContentConfig(task_type=task_type),
        )
        vectors.extend([list(e.values) for e in resp.embeddings])
    return vectors


def embed_sparse_batch(
    sparse_model: SparseTextEmbedding,
    texts: list[str],
) -> list[models.SparseVector]:
    return [
        models.SparseVector(
            indices=emb.indices.tolist(),
            values=emb.values.tolist(),
        )
        for emb in sparse_model.embed(texts)
    ]


def parse_runbook_chunks(runbooks_dir: Path) -> list[dict]:
    chunks: list[dict] = []
    for path in sorted(runbooks_dir.glob("RB-*.md")):
        raw = path.read_text(encoding="utf-8").strip()
        stem_parts = path.stem.split("_", 1)
        runbook_id = stem_parts[0]
        slug = stem_parts[1] if len(stem_parts) > 1 else ""
        break_class = FILENAME_TO_BREAK_CLASS[slug]

        lines = raw.splitlines()
        title = lines[0].lstrip("# ").strip()
        body = "\n".join(lines[1:]).strip()
        sections = re.split(r"(?m)^##\s+", body)

        sec_num = 0
        for sec in sections:
            sec = sec.strip()
            if not sec:
                continue
            sec_num += 1
            sec_lines = sec.splitlines()
            heading = sec_lines[0].strip()
            content = "\n".join(sec_lines[1:]).strip()
            chunk_id = f"{runbook_id}#sec-{sec_num}"
            full_text = f"{title} | Section: {heading}\n{content}"

            chunks.append(
                {
                    "id": deterministic_uuid(chunk_id),
                    "text": full_text,
                    "payload": {
                        "chunk_id": chunk_id,
                        "runbook_id": runbook_id,
                        "title": title,
                        "section_num": sec_num,
                        "section_heading": heading,
                        "break_class": break_class,
                        "source_uri": f"gs://{settings.gcs_raw_bucket}/raw/runbooks/{path.name}",
                        "text": full_text,
                    },
                }
            )
    return chunks


def fetch_closed_incidents() -> list[dict]:
    query = """
        SELECT incident_id, break_class, currency_pair, counterparty_lei,
               priority, status, summary, root_cause_notes, resolution_steps,
               CONVERT(VARCHAR(33), created_at_utc, 127) AS created_at_utc,
               CONVERT(VARCHAR(33), closed_at_utc, 127) AS closed_at_utc
        FROM dbo.ops_incidents
        WHERE status = 'CLOSED'
        ORDER BY incident_id
    """
    records: list[dict] = []
    with pyodbc.connect(settings.mssql_conn_str, timeout=15) as conn:
        rows = conn.cursor().execute(query).fetchall()
        for r in rows:
            text = (
                f"Incident {r.incident_id} | Break Class: {r.break_class} | "
                f"Pair: {r.currency_pair} | Priority: {r.priority}\n"
                f"Summary: {r.summary}\n"
                f"Root Cause: {r.root_cause_notes}\n"
                f"Resolution: {r.resolution_steps}"
            )
            records.append(
                {
                    "id": deterministic_uuid(r.incident_id),
                    "text": text,
                    "payload": {
                        "incident_id": r.incident_id,
                        "break_class": r.break_class,
                        "currency_pair": r.currency_pair.strip(),
                        "counterparty_lei": r.counterparty_lei.strip(),
                        "priority": r.priority,
                        "status": r.status,
                        "summary": r.summary,
                        "root_cause_notes": r.root_cause_notes,
                        "resolution_steps": r.resolution_steps,
                        "created_at_utc": r.created_at_utc,
                        "closed_at_utc": r.closed_at_utc,
                        "text": text,
                    },
                }
            )
    return records


def recreate_hybrid_collection(
    qdrant: QdrantClient,
    name: str,
    dense_dim: int,
    keyword_fields: list[str],
) -> None:
    if qdrant.collection_exists(name):
        qdrant.delete_collection(name)

    qdrant.create_collection(
        collection_name=name,
        vectors_config={
            "dense": models.VectorParams(
                size=dense_dim,
                distance=models.Distance.COSINE,
            ),
        },
        sparse_vectors_config={
            "sparse": models.SparseVectorParams(
                modifier=models.Modifier.IDF,
            ),
        },
    )
    for field in keyword_fields:
        qdrant.create_payload_index(
            collection_name=name,
            field_name=field,
            field_schema=models.PayloadSchemaType.KEYWORD,
        )


def upsert_hybrid_records(
    qdrant: QdrantClient,
    genai_client: genai.Client,
    sparse_model: SparseTextEmbedding,
    collection_name: str,
    records: list[dict],
    keyword_fields: list[str],
) -> int:
    texts = [r["text"] for r in records]
    dense_vecs = embed_dense_batch(genai_client, texts, task_type="RETRIEVAL_DOCUMENT")
    sparse_vecs = embed_sparse_batch(sparse_model, texts)
    dense_dim = len(dense_vecs[0])

    recreate_hybrid_collection(qdrant, collection_name, dense_dim, keyword_fields)

    points = [
        models.PointStruct(
            id=rec["id"],
            vector={
                "dense": d_vec,
                "sparse": s_vec,
            },
            payload=rec["payload"],
        )
        for rec, d_vec, s_vec in zip(records, dense_vecs, sparse_vecs, strict=True)
    ]
    qdrant.upsert(collection_name=collection_name, points=points, wait=True)
    return qdrant.count(collection_name=collection_name, exact=True).count


def smoke_hybrid_search(
    qdrant: QdrantClient,
    genai_client: genai.Client,
    sparse_model: SparseTextEmbedding,
    query_text: str,
) -> None:
    q_dense = embed_dense_batch(genai_client, [query_text], task_type="RETRIEVAL_QUERY")[0]
    q_sparse = embed_sparse_batch(sparse_model, [query_text])[0]

    rb_hits = qdrant.query_points(
        collection_name=RUNBOOKS_COLLECTION,
        prefetch=[
            models.Prefetch(query=q_dense, using="dense", limit=10),
            models.Prefetch(query=q_sparse, using="sparse", limit=10),
        ],
        query=models.FusionQuery(fusion=models.Fusion.RRF),
        limit=2,
    ).points

    inc_hits = qdrant.query_points(
        collection_name=INCIDENTS_COLLECTION,
        prefetch=[
            models.Prefetch(query=q_dense, using="dense", limit=10),
            models.Prefetch(query=q_sparse, using="sparse", limit=10),
        ],
        query=models.FusionQuery(fusion=models.Fusion.RRF),
        limit=2,
    ).points

    print("\nHybrid RRF Smoke Check:")
    print(f"  Query: {query_text!r}")
    for h in rb_hits:
        p = h.payload
        print(f"  - Runbook  [{h.score:.4f}]: {p['chunk_id']} ({p['break_class']}) — {p['section_heading']}")
    for h in inc_hits:
        p = h.payload
        print(f"  - Incident [{h.score:.4f}]: {p['incident_id']} ({p['break_class']} | {p['currency_pair']})")


def main() -> None:
    genai_client = genai.Client(api_key=settings.google_api_key)
    sparse_model = SparseTextEmbedding(model_name="Qdrant/bm25")
    qdrant = QdrantClient(url=settings.qdrant_url)

    runbook_chunks = parse_runbook_chunks(settings.runbooks_dir)
    closed_incidents = fetch_closed_incidents()

    rb_count = upsert_hybrid_records(
        qdrant,
        genai_client,
        sparse_model,
        RUNBOOKS_COLLECTION,
        runbook_chunks,
        keyword_fields=["runbook_id", "break_class"],
    )
    inc_count = upsert_hybrid_records(
        qdrant,
        genai_client,
        sparse_model,
        INCIDENTS_COLLECTION,
        closed_incidents,
        keyword_fields=["break_class", "currency_pair", "counterparty_lei", "priority"],
    )

    print("Qdrant hybrid collections ready:")
    print(f"  - {RUNBOOKS_COLLECTION:20s}: {rb_count} points (dense=3072d + sparse=bm25)")
    print(f"  - {INCIDENTS_COLLECTION:20s}: {inc_count} points (dense=3072d + sparse=bm25)")

    smoke_hybrid_search(
        qdrant,
        genai_client,
        sparse_model,
        "Inbound MT300 field :57A: expired correspondent BIC ERR_SSI_001",
    )


if __name__ == "__main__":
    main()