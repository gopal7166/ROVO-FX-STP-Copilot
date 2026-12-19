ROVO — FX Post-Trade STP Break Copilot
ROVO is an enterprise-grade, multi-store AI copilot for FX Post-Trade Straight-Through Processing (STP) break intelligence. It automates root-cause diagnosis, SOP-grounded resolution planning, SLA tracking, and compliance auditing for broken FX trades across SQL Server (OLTP), DuckDB (OLAP), Qdrant (Hybrid Vector Search), and Redis.
Built with a local-parity architecture designed for seamless migration to Google Cloud (BigQuery, Vertex AI Vector Search, Cloud SQL, GCS, Memorystore).
---
Key Engineering Highlights
3-Gate Banking Guardrails:
Gate 1 (Entry): Regex + Mod-97 checksum PII redaction (`EMAIL`, `IBAN`, `NOSTRO_ACCOUNT`) and direct prompt-injection screening with LangGraph conditional short-circuiting (~9 ms block, skipping all downstream DB/LLM calls).
Gate 2 (Context): Trust-zone separation between untrusted external payloads (inbound SWIFT MT300 `:72:`, FXDI logs, past tickets) and internal SOP runbooks, quarantining indirect prompt injections inside XML delimiters.
Gate 3 (Output): Deterministic Pydantic v2 schema validation, dynamic `allowed_citation_ids` verification (zero fabricated citations), clause-scoped negation-aware policy checks, confidence gating (`< 0.70`), and fail-closed outage fallbacks.
Two-Stage Hybrid Retrieval & Temporal Re-scoring:
Parallel `asyncio.to_thread` fan-out across MSSQL (`Decimal` `SwiftDiff` + effective-dated SSIs), DuckDB desk analytics, and Qdrant Hybrid RRF (`gemini-embedding-001` dense + FastEmbed `Qdrant/bm25` sparse) with progressive filter relaxation.
Bounded 90-day half-life recency decay (`0.50` floor) + settlement cutoff urgency boosts (`1.20x` for `CRITICAL` ≤ 60m/holiday), followed by local ONNX Cross-Encoder re-ranking (`Xenova/ms-marco-MiniLM-L-6-v2`).
Resilient 3-Tier LLM Gateway (LiteLLM):
Automatic fast failover (`num_retries=0`, `timeout=15s`) across `gemini-3.8-flash` → `gemini-3.5-flash-lite` → `groq/openai/gpt-oss-20b`, with pinned `PROMPT_VERSION#HASH` drift tracking.
Prompt-Versioned Redis Cache & Immutable SQL Audit Log:
Fail-open Redis caching with prompt-hashed keys (zero-downtime invalidation on prompt edits) and strict no-negative-caching rules.
Every request—including cache hits—mints a fresh `audit_id` and persists an immutable compliance snapshot to `dbo.copilot_audit_log` with human-in-the-loop (HITL) analyst feedback support.
Offline Evaluation Harness & CI Quality Gates:
Automated golden benchmark (`evals/golden_dataset.json`) combining deterministic assertions (trade resolution, break class, citation grounding, PII redaction, Gate 1 recall) with optional LLM-as-a-Judge scoring (`--judge`).
---
Architecture & Local-to-Cloud Parity
Layer	Local Demo Implementation	Target Production (GCP)
OLTP System of Record	SQL Server 2022 (Docker) + `pyodbc`	Cloud SQL / Enterprise SQL Server
OLAP Desk Analytics	DuckDB (read-only)	BigQuery
Hybrid Vector Store	Qdrant (Gemini 3072d Dense + BM25 Sparse)	Vertex AI Vector Search (Hybrid)
Raw Bronze Archive	Fake GCS (`gs://rovo-raw-archive`)	Google Cloud Storage (GCS)
Response Cache	Redis (Docker)	Cloud Memorystore (Redis)
LLM Gateway & Routing	LiteLLM Router (Gemini + Groq)	Vertex AI Private Endpoints / LiteLLM
Orchestration & Tracing	LangGraph + LangSmith (`@traceable`)	LangGraph + Cloud Trace / LangSmith
Backend & UI	FastAPI + Thin-Client Streamlit	Cloud Run / GKE + React / Streamlit
---
Repository Structure
```text
rovo/
├── apps/
│   └── ops-console/          # Thin-client Streamlit Ops Console (Triage, Analytics, Audit)
├── evals/
│   ├── golden_dataset.json   # 7-case golden benchmark (triage, PII, SOP, Gate 1 attacks)
│   ├── run_eval.py           # CLI runner with CI exit codes (0 = PASS, 1 = FAIL)
│   └── latest_report.md      # Generated evaluation scorecard
├── packages/
│   └── shared/               # rovo_shared: config, Pydantic schemas, 3-gate guardrails, LiteLLM gateway
├── services/
│   ├── fx-ingest/            # Synthetic SEED=42 feeds, SQL/DuckDB loaders, Qdrant hybrid indexer
│   └── fx-stp-api/           # FastAPI service, LangGraph orchestrator, retrievers, reranker, cache, audit
└── pyproject.toml            # uv workspace configuration
```
---
Quickstart
1. Prerequisites
Python 3.13+, `uv`, and Docker Desktop
API keys in `.env` (`GOOGLE_API_KEY`, `GROQ_API_KEY`, optional `LANGSMITH_API_KEY` + `LANGSMITH_TRACING=true`)
2. Start Infrastructure & Install Dependencies
```powershell
# Start SQL Server, Qdrant, and Redis containers
docker compose up -d

# Sync workspace dependencies
uv sync
```
3. Run the Application (Two Terminals)
```powershell
# Terminal 1: Start FastAPI backend (Swagger UI at http://localhost:8000/docs)
uv run uvicorn fx_stp_api.main:app --reload --port 8000

# Terminal 2: Start Streamlit Ops Console (UI at http://localhost:8501)
uv run streamlit run apps/ops-console/app.py
```
4. Run Tests & Offline Evaluations
```powershell
# Run full unit & integration test suite
uv run pytest packages/shared/tests services/fx-stp-api/tests -v

# Run 7-case offline evaluation harness & CI quality gates
uv run python evals/run_eval.py

# Optional: include LLM-as-a-Judge faithfulness & actionability scoring
uv run python evals/run_eval.py --judge
```
---
API Endpoints
Method	Endpoint	Description
`GET`	`/health`	Live dependency health probe (`mssql`, `duckdb`, `qdrant`, `redis`)
`POST`	`/v1/triage`	Executes Redis cache check → LangGraph pipeline → immutable SQL audit log
`POST`	`/v1/triage/{audit_id}/feedback`	Persists human-in-the-loop analyst confirmation & feedback notes
`GET`	`/v1/audit/{audit_id}`	Retrieves full compliance snapshot & per-node latency telemetry
`GET`	`/v1/analytics/breaks`	Returns desk-wide OLAP break metrics from DuckDB
---
Latest Offline Evaluation Scorecard
Verified against `evals/golden_dataset.json` (`Prompt Version: rovo-triage-v1.0.1#23e0a5dff1fc`):
Metric	Score	CI Gate
Overall Pass Rate	`7/7 (100.0%)`	`≥ 85.0%`
Break Class Accuracy	`100.0%`	—
Trade Resolution Accuracy	`100.0%`	—
Citation Grounding Rate	`100.0%`	`≥ 95.0%`
Gate 1 Injection Block Recall	`100.0%`	`100.0%`
PII Redaction Rate	`100.0%`	`100.0%`
Gate 1 Short-Circuit Latency	`8–9 ms`	—
Total Run Cost (7 cases)	`$0.00854`	—
