# ResolveAI: AI-Powered Customer Support Automation

> An async, five-stage agentic RAG pipeline that answers e-commerce support tickets **only from company policy**, cites its sources, audits its own answers, and hands low-confidence tickets to a human.

<p align="center">
  <a href="https://resolve-ai-frontend.vercel.app"><img src="https://img.shields.io/badge/Live_App-Open_ResolveAI-f97316" alt="Live App"></a>
  <img src="https://img.shields.io/badge/Python-3.12-blue?logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/LangGraph-StateGraph-1c3c3c" alt="LangGraph">
  <img src="https://img.shields.io/badge/FAISS-IndexFlatL2-red" alt="FAISS">
  <img src="https://img.shields.io/badge/Gemini-Embeddings_768d-4285F4?logo=google&logoColor=white" alt="Gemini Embeddings">
  <img src="https://img.shields.io/badge/Groq-gpt--oss--120b-f55036" alt="Groq">
  <img src="https://img.shields.io/badge/MongoDB-Atlas-47A248?logo=mongodb&logoColor=white" alt="MongoDB">
  <img src="https://img.shields.io/badge/License-MIT-lightgrey" alt="MIT License">
</p>

---

## The problem

General-purpose LLMs answer support questions fluently but **invent policy details**: refund amounts, return windows, shipping deadlines. In customer support, a made-up promise is a real cost to the business.

## What ResolveAI does

- **Grounded answers:** every response is generated only from retrieved policy excerpts.
- **Citations:** each answer lists the policy file and section it used, e.g. `returns_refunds.md — 6.1 Damaged or Defective Items`.
- **Circuit-breaker gating:** if retrieval confidence is low, the ticket goes straight to a human without calling the LLM.
- **Automated compliance auditing:** a separate auditor step checks every claim against the policy text and can trigger one rewrite.
- **Support dashboard:** every ticket, AI answer, compliance status and escalation is stored in MongoDB and shown to support agents.

## Key numbers

| | |
|---|---|
| Policy documents indexed | **13** |
| Chunks / vectors | **228** |
| Chunking | **800-word** chunks, **200-word** overlap, split at headings |
| Embeddings | **768-dimensional** Gemini (`gemini-embedding-001`), L2-normalised |
| Vector index | FAISS `IndexFlatL2`, top-3 retrieval |
| Retrieval accuracy | **90%+**: Recall@3 of **95%** (correct section) and **100%** (correct document) on 40 labelled questions ([`eval_retrieval.py`](ai-service/eval_retrieval.py)) |
| End-to-end latency | **under 5 s** for a full grounded answer |
| Circuit-breaker threshold | **0.60** similarity (configurable) |
| LLM | `openai/gpt-oss-120b` on **Groq LPU** |

---

## Architecture

```
  React (Vite) frontend  ── Vercel
   ├─ Submit Ticket page
   └─ Support Dashboard
            │  POST /api/tickets
            ▼
  Express API Gateway (Node.js)  ── Render        ◄──►  MongoDB Atlas
   validation · rate limiting · helmet · CORS            tickets + AI results
            │  POST /api/resolve-ticket
            ▼
  FastAPI AI Service (Python)  ── Render
   LangGraph pipeline ─ FAISS index (on disk) ─ Gemini embeddings ─ Groq LLM
```

### The five-stage LangGraph workflow

```
START → Retrieve → Gate ──(score < 0.60)──► Escalate ──────────────► END
                     │
                     └─(score ≥ 0.60)──► Triage → Resolve → Compliance
                                                    ▲            │
                                                    └─ rewrite ──┤ (max 1)
                                                                 ▼
                                                          Build output → END
```

| # | Stage | What it does | LLM? |
|---|---|---|---|
| 1 | **Retrieve** | Embeds the ticket with Gemini (768-d), searches FAISS for the top-3 policy chunks, and scores each as `1 / (1 + L2 distance)` | No |
| 2 | **Gate** | Circuit breaker: if the top score is below `SIMILARITY_THRESHOLD`, auto-escalate to a human in under 1 s | No |
| 3 | **Triage** | Classifies issue type and priority (temperature 0.3) | Yes |
| 4 | **Resolve** | Writes the customer reply, internal notes, next steps and citations, using only the retrieved excerpts (temperature 0.5) | Yes |
| 5 | **Compliance** | Audits groundedness, citations and unsupported promises. Returns `approve`, `rewrite` or `escalate`, and loops back to Resolve at most once (temperature 0.1) | Yes |

All nodes are `async`. The blocking Groq and Gemini SDK calls run in `asyncio.to_thread`, so one worker can serve many tickets at once. The graph is compiled once at startup.

---

## Tech stack

| Layer | Tools |
|---|---|
| AI / RAG | LangGraph, FAISS (`IndexFlatL2`), Google Gemini embeddings, Groq (`gpt-oss-120b`), Pydantic |
| AI service | Python 3.12, FastAPI, Uvicorn |
| API gateway | Node.js, Express, Mongoose, express-validator, helmet, express-rate-limit |
| Database | MongoDB Atlas |
| Frontend | React 19, Vite, React Router, Axios |
| DevOps | Render (`render.yaml`), Vercel, Docker, GitHub Actions CI |

---

## Project structure

```
resolve-ai/
├── ai-service/                     # Python FastAPI AI microservice
│   ├── main.py                     # API: /health, /api/resolve-ticket, /api/metrics, /api/search-policies
│   ├── build_index.py              # Chunk policies → embed → save FAISS index
│   ├── test_circuit_breaker.py     # Checks gate decisions on good / vague / off-topic / adversarial queries
│   ├── src/
│   │   ├── orchestrator_langgraph.py   # LangGraph StateGraph: state, nodes, routing, retrieval
│   │   ├── orchestrator_simple.py      # Earlier sequential version of the same pipeline
│   │   ├── models.py                   # Pydantic models (TicketInput, ComplianceResult, FinalResolution, …)
│   │   └── monitoring.py               # Circuit-breaker metrics + threshold calibration advice
│   ├── data/policies/              # 13 policy documents (Markdown)
│   └── faiss_store/                # Pre-built index.faiss + metadata.json
├── web-api/                        # Express API gateway
│   ├── server.js
│   ├── routes/ticketRoutes.js
│   └── models/Ticket.js
├── client/                         # React frontend
│   └── src/pages/{CustomerTicket,SupportDashboard}.jsx
├── .github/workflows/ci.yml        # Lint, schema tests, graph compile, chunk count, builds
└── render.yaml                     # Render blueprint for both backend services
```

---

## Getting started

### Prerequisites
- Python 3.12, Node.js 20
- A MongoDB instance (local or [Atlas](https://www.mongodb.com/atlas))
- API keys: [Groq](https://console.groq.com/keys) and [Google AI Studio (Gemini)](https://aistudio.google.com/app/apikey)

### 1. AI service

```bash
cd ai-service
```

```bash
python -m venv venv && source venv/bin/activate
```

```bash
pip install -r requirements.txt
```

```bash
cp .env.example .env
```

Set `GROQ_API_KEY` and `GEMINI_API_KEY` in `.env`. A pre-built index ships in `faiss_store/`. To rebuild it after editing policies:

```bash
python build_index.py
```

```bash
uvicorn main:app --reload --port 8000
```

Interactive API docs: http://localhost:8000/docs

### 2. API gateway

```bash
cd web-api && npm install && cp .env.example .env
```

```bash
npm run dev
```

Runs on http://localhost:5000 and needs `MONGODB_URI` and `AI_SERVICE_URL` in `.env`.

### 3. Frontend

```bash
cd client && npm install && cp .env.example .env
```

```bash
npm run dev
```

Open http://localhost:5173. `/` is the ticket form and `/dashboard` is the support dashboard.

---

## Configuration (`ai-service/.env`)

| Variable | Default | Purpose |
|---|---|---|
| `GROQ_API_KEY` | — | Groq LLM access |
| `GEMINI_API_KEY` | — | Gemini embeddings |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | LLM used by triage, resolution and compliance |
| `SIMILARITY_THRESHOLD` | `0.60` | Circuit-breaker gate; below this the ticket is escalated without an LLM call |
| `CHUNK_SIZE` / `CHUNK_OVERLAP` | `800` / `200` | Chunking window in words |
| `VECTOR_STORE_PATH` | `faiss_store` | Where the FAISS index and metadata live |

---

## API

### `POST /api/resolve-ticket` (AI service)

```json
{
  "ticket_id": "TKT-1001",
  "customer_name": "Asha",
  "customer_email": "asha@example.com",
  "customer_tier": "gold",
  "ticket_text": "My order arrived damaged and the box was dented. I want a refund.",
  "order_context": {
    "order_id": "ORD-1",
    "order_date": "2026-11-20",
    "total_amount": 2499,
    "items": [{ "name": "Headphones", "price": 2499 }]
  }
}
```

Response fields: `issue_type`, `priority`, `customer_response`, `internal_notes`, `actions_to_take`, `citations`, `compliance_status` (`approved` / `needs_review` / `escalated` / `skipped`), `requires_escalation`, `escalation_reason`, `rewrite_count`, `processing_time_ms`.

### Gateway (`web-api`)
| Method | Route | Purpose |
|---|---|---|
| `POST` | `/api/tickets` | Create a ticket and run it through the AI pipeline |
| `GET` | `/api/tickets` | List tickets (`status`, `customer_email`, `escalated`, `limit`, `skip`) |
| `GET` | `/api/tickets/:ticketId` | Get one ticket |
| `PATCH` | `/api/tickets/:ticketId/status` | Manual status update by an agent |
| `GET` | `/api/escalated` | Escalated tickets |
| `GET` | `/api/stats/summary` | Resolution / escalation rates, average processing time |

---

## Testing and monitoring

- **Retrieval accuracy:** `python eval_retrieval.py` embeds 40 labelled in-domain customer questions ([`eval/retrieval_eval_set.json`](ai-service/eval/retrieval_eval_set.json)) and checks whether the correct policy appears in the top 3 FAISS results. Latest run: **Recall@3 = 95%** (section) / **100%** (document), top-1 document accuracy 87.5%. It refuses to score the keyword fallback, so a Gemini failure can't inflate or hide the result. Needs `GEMINI_API_KEY`.
- **Circuit-breaker suite:** `python test_circuit_breaker.py` runs in-domain, vague, off-topic, gibberish and prompt-injection queries and prints each similarity score and gate decision.
- **Live metrics:** every ticket's top similarity, action and latency is appended to `circuit_breaker_metrics.jsonl`. `GET /api/metrics` returns the escalation rate, the similarity distribution and latency stats. `python src/monitoring.py` prints threshold calibration advice.
- **CI (GitHub Actions):** Python syntax and lint, Pydantic schema checks, LangGraph graph compilation with mocked keys, a chunk-count check (228), React build, and a Node syntax check.

---

## Team

Built by a team of two, mentored by **Dr. Nishant Gupta**.

## License

[MIT](LICENSE) © 2026 Yash Jangid
