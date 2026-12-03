"""
LangGraph-based orchestrator for the ResolveAI 5-stage agentic pipeline.

Replaces the sequential await-chain in orchestrator_simple.py with a formal
StateGraph that makes the workflow structure explicit, enables conditional
routing, supports the compliance rewrite cycle, and integrates with
LangSmith tracing out of the box.

Graph topology:
    [START]
      │
      ▼
  retrieval_node          ← FAISS semantic search + Gemini embed
      │
      ▼
  gate_node               ← Circuit breaker: similarity < threshold?
      │
    ╔═╧═════════════╗
    ▼               ▼
escalate_node    triage_node     ← LLM: classify issue_type + priority
                    │
                    ▼
              resolution_node    ← LLM: generate grounded, cited response
                    │
                    ▼
              compliance_node    ← LLM: audit citations + groundedness
                    │
                ╔═══╧═══╗
                ▼       ▼
          [END]    resolution_node   ← rewrite loop (max MAX_REWRITE_ATTEMPTS)
"""
import asyncio
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, TypedDict

import faiss
import numpy as np
from dotenv import load_dotenv
from google import genai
from google.genai import types as genai_types
from groq import Groq
from langgraph.graph import END, START, StateGraph

from src.models import ComplianceResult, FinalResolution, TicketInput

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
SIMILARITY_THRESHOLD = float(os.getenv("SIMILARITY_THRESHOLD", "0.60"))
CHUNK_SIZE    = int(os.getenv("CHUNK_SIZE",    "800"))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "200"))
MAX_REWRITE_ATTEMPTS = 1

TRIAGE_SYSTEM_PROMPT = (
    "You are a customer support triage specialist. "
    "Your ONLY job is to classify incoming support tickets. "
    "Respond exclusively with the requested JSON object — no prose, no markdown fences."
)

RESOLUTION_SYSTEM_PROMPT = (
    "You are a customer support resolution agent. "
    "You MUST base every claim strictly on the policy excerpts provided in the user message. "
    "If the provided policies do not cover the customer's issue, say so explicitly. "
    "Never invent policy rules, refund amounts, or deadlines. "
    "Respond exclusively with the requested JSON object — no prose, no markdown fences."
)

COMPLIANCE_SYSTEM_PROMPT = (
    "You are a compliance auditor for customer support responses. "
    "Check whether the proposed response is fully grounded in the provided policy excerpts. "
    "Flag any claim that is not directly supported by the cited policies. "
    "Respond exclusively with the requested JSON object — no prose, no markdown fences."
)

# ---------------------------------------------------------------------------
# API clients
# ---------------------------------------------------------------------------
gemini_api_key = os.getenv("GEMINI_API_KEY")
gemini_client = genai.Client(api_key=gemini_api_key) if gemini_api_key else None

_groq_client = None
MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
EMBEDDING_MODEL = "gemini-embedding-001"
# gemini-embedding-001 is Matryoshka-trained: 768 dims keeps nearly all quality
# at 1/4 the size of the 3072 default. Truncated outputs are not unit-length,
# so embed_text() L2-normalises them before they go into / query FAISS.
EMBEDDING_DIM = 768

PROJECT_DIRECTORY = Path(__file__).resolve().parent.parent
POLICIES_DIRECTORY = PROJECT_DIRECTORY / "data" / "policies"
configured_faiss_dir = Path(os.getenv("VECTOR_STORE_PATH", "faiss_store"))
FAISS_DIRECTORY = (
    configured_faiss_dir
    if configured_faiss_dir.is_absolute()
    else PROJECT_DIRECTORY / configured_faiss_dir
)
FAISS_INDEX_PATH    = FAISS_DIRECTORY / "index.faiss"
FAISS_METADATA_PATH = FAISS_DIRECTORY / "metadata.json"

faiss_index: Any = None
indexed_policies: list = []


def get_groq_client() -> Groq:
    global _groq_client
    if _groq_client is None:
        _groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))
    return _groq_client


# ---------------------------------------------------------------------------
# LangGraph State — TypedDict so nodes can partially update it
# ---------------------------------------------------------------------------
class ResolveState(TypedDict):
    # Input
    ticket_text: str
    order_context: dict

    # Step 1 — Retrieval
    retrieved_chunks: list[dict]
    top_similarity: float

    # Step 2 — Gate decision
    escalated: bool

    # Step 3 — Triage
    classification: dict

    # Step 4 — Resolution
    resolution: dict

    # Step 5 — Compliance
    compliance: dict          # raw compliance dict (from ComplianceResult)
    rewrite_count: int
    rewrite_instructions: str # Feedback from compliance audit for rewrite loop
    compliance_status: str    # "approved" | "needs_review" | "escalated" | "skipped"

    # Final assembled output
    output: dict


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def safe_json(text: str, fallback: dict) -> dict:
    try:
        return json.loads(text)
    except Exception:
        match = re.search(r"(\{.*\}|\[.*\])", text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except Exception:
                pass
    return fallback


async def chat(prompt: str, temperature: float = 0.3, system_prompt: str | None = None) -> str:
    """Async LLM call via Groq SDK, offloaded to thread pool."""
    client = get_groq_client()
    messages: list[dict] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    def _blocking():
        resp = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            temperature=temperature,
        )
        return resp.choices[0].message.content or ""

    text = await asyncio.to_thread(_blocking)
    return re.sub(r"```(?:json)?", "", text).replace("```", "").strip()


# ---------------------------------------------------------------------------
# FAISS index management (unchanged from orchestrator_simple.py)
# ---------------------------------------------------------------------------
def load_and_chunk_policy_documents() -> list[dict]:
    all_chunks: list[dict] = []
    policy_files = list(POLICIES_DIRECTORY.glob("*.md"))
    step = max(1, CHUNK_SIZE - CHUNK_OVERLAP)

    for policy_file in policy_files:
        print(f"Reading: {policy_file.name}")
        content = policy_file.read_text(encoding="utf-8")
        sections: list[tuple[str, str]] = []
        current_heading = "Introduction"
        current_lines: list[str] = []

        for line in content.split("\n"):
            if line.startswith("#"):
                if current_lines:
                    sections.append((current_heading, "\n".join(current_lines)))
                current_heading = line.strip("# ")
                current_lines = []
            else:
                current_lines.append(line)
        if current_lines:
            sections.append((current_heading, "\n".join(current_lines)))

        for section_number, (heading, section_text) in enumerate(sections):
            words = section_text.split()
            if not words:
                continue
            chunk_index = 0
            start = 0
            while start < len(words):
                chunk_text = " ".join(words[start : start + CHUNK_SIZE])
                if chunk_text.strip():
                    all_chunks.append({
                        "id": f"{policy_file.stem}-section-{section_number}-chunk-{chunk_index}",
                        "source": policy_file.name,
                        "section": heading,
                        "text": chunk_text,
                    })
                    chunk_index += 1
                start += step

    print(f"\nCreated {len(all_chunks)} policy chunks "
          f"(size={CHUNK_SIZE}, overlap={CHUNK_OVERLAP}, step={step}).")
    return all_chunks


def embed_text(text: str) -> list[float]:
    """Embed one text with Gemini at EMBEDDING_DIM dims, L2-normalised."""
    response = gemini_client.models.embed_content(
        model=EMBEDDING_MODEL,
        contents=text,
        config=genai_types.EmbedContentConfig(output_dimensionality=EMBEDDING_DIM),
    )
    vec = np.asarray(response.embeddings[0].values, dtype="float32")
    norm = float(np.linalg.norm(vec))
    return (vec / norm).tolist() if norm > 0 else vec.tolist()


def create_embeddings(texts):
    if not gemini_client:
        raise ValueError("GEMINI_API_KEY not set")
    is_list = isinstance(texts, list)
    text_list = texts if is_list else [texts]
    total = len(text_list)
    embeddings = []
    batch_size = 10

    for batch_start in range(0, total, batch_size):
        batch = text_list[batch_start : batch_start + batch_size]
        if batch_start % 50 == 0 and batch_start > 0:
            print(f"  Embedded {batch_start}/{total} chunks...")
        for text in batch:
            max_attempts = 5
            for attempt in range(max_attempts):
                try:
                    embeddings.append(embed_text(text))
                    break
                except Exception as e:
                    if attempt == max_attempts - 1:
                        raise
                    import time
                    if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
                        # Free tier is 100 embed calls/min: wait for the window
                        # to reset (use the server's retryDelay when it sends one).
                        m = re.search(r"retry in ([\d.]+)s", str(e))
                        wait = (float(m.group(1)) if m else 30.0) + 2
                        logger.warning(f"Embed rate-limited, waiting {wait:.0f}s")
                    else:
                        wait = (attempt + 1) * 2
                        logger.warning(f"Embed attempt {attempt+1} failed, retry in {wait}s: {e}")
                    time.sleep(wait)
    print(f"  ✓ Completed {total}/{total} embeddings")
    return embeddings if is_list else embeddings[0]


def build_policy_index() -> None:
    global faiss_index, indexed_policies

    if FAISS_INDEX_PATH.exists() and FAISS_METADATA_PATH.exists():
        print("Loading pre-built FAISS index...")
        try:
            import time
            t0 = time.time()
            faiss_index = faiss.read_index(str(FAISS_INDEX_PATH))
            saved = json.loads(FAISS_METADATA_PATH.read_text())
            indexed_policies = saved.get("policies", [])
        except Exception as e:
            raise RuntimeError(f"FAISS index loading failed: {e}")
        if faiss_index.d != EMBEDDING_DIM:
            raise RuntimeError(
                f"FAISS index has {faiss_index.d}-dim vectors but queries are embedded at "
                f"{EMBEDDING_DIM} dims. Delete {FAISS_DIRECTORY} and run build_index.py."
            )
        print(f"✓ Loaded {len(indexed_policies)} vectors ({faiss_index.d}-dim) in {time.time()-t0:.2f}s")
        return

    logger.warning("Pre-built index not found — building from scratch (3-5 min).")
    FAISS_DIRECTORY.mkdir(parents=True, exist_ok=True)
    import time
    t0 = time.time()
    current_policies = load_and_chunk_policy_documents()
    texts = [p["text"] for p in current_policies]
    embeddings_list = create_embeddings(texts)
    matrix = np.array(embeddings_list, dtype="float32")
    dim = matrix.shape[1]
    faiss_index = faiss.IndexFlatL2(dim)
    faiss_index.add(matrix)
    indexed_policies = current_policies
    faiss.write_index(faiss_index, str(FAISS_INDEX_PATH))
    FAISS_METADATA_PATH.write_text(json.dumps({
        "policies": indexed_policies,
        "embedding_model": EMBEDDING_MODEL,
        "embedding_dim": dim,
        "created_at": datetime.now().isoformat(),
    }))
    print(f"✓ Built index: {len(indexed_policies)} vectors in {time.time()-t0:.2f}s")


def keyword_search_fallback(query: str, k: int = 3) -> list[dict]:
    if not indexed_policies:
        return []
    q_lower = query.lower()
    q_words = set(q_lower.split())
    scored = []
    for p in indexed_policies:
        p_words = set(p["text"].lower().split())
        score = len(q_words & p_words) + (10 if q_lower in p["text"].lower() else 0)
        if score > 0:
            scored.append({
                "citation": f"{p['source']} — {p['section']}",
                "text": p["text"],
                "similarity": round(min(score / 20.0, 0.9), 3),
            })
    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return scored[:k] or [
        {"citation": f"{p['source']} — {p['section']}", "text": p["text"], "similarity": 0.5}
        for p in indexed_policies[:k]
    ]


async def search_policies(query: str, number_of_results: int = 3) -> list[dict]:
    """
    Async semantic search: embeds the query via Gemini (in a thread pool),
    then queries the FAISS index and returns top-k chunks with similarity scores.
    Falls back to keyword search if the Gemini API call fails.
    """
    try:
        query_embedding = await asyncio.to_thread(embed_text, query)
        qvec = np.array([query_embedding], dtype="float32")
        distances, indices = faiss_index.search(qvec, number_of_results)

        results = []
        for idx, dist in zip(indices[0], distances[0]):
            p = indexed_policies[idx]
            results.append({
                "citation": f"{p['source']} — {p['section']}",
                "text": p["text"],
                "similarity": round(float(1.0 / (1.0 + dist)), 3),
            })
        if results:
            logger.debug(f"Semantic search: query='{query[:50]}...' top_score={results[0]['similarity']:.3f}")
        return results
    except Exception as e:
        logger.error(f"Semantic search error: {e}")
        return keyword_search_fallback(query, number_of_results)


# ---------------------------------------------------------------------------
# LangGraph nodes — each is an async function that accepts + returns state
# ---------------------------------------------------------------------------

async def retrieval_node(state: ResolveState) -> dict:
    """
    Node 1 — Semantic search.
    Queries the FAISS index with Gemini embeddings via search_policies.
    """
    query = state["ticket_text"]
    chunks = await search_policies(query, 3)
    top_score = chunks[0]["similarity"] if chunks else 0.0
    return {"retrieved_chunks": chunks, "top_similarity": top_score}


async def gate_node(state: ResolveState) -> dict:
    """
    Node 2 — Circuit breaker gate.
    Decides whether to escalate (similarity too low) or proceed to triage.
    Sets state["escalated"] — the conditional edge reads this flag.
    """
    top_score = state["top_similarity"]
    if top_score < SIMILARITY_THRESHOLD or not state["retrieved_chunks"]:
        logger.warning(
            f"[gate] Circuit breaker triggered — score={top_score:.3f} < {SIMILARITY_THRESHOLD}"
        )
        return {"escalated": True}
    logger.info(f"[gate] Passed — score={top_score:.3f} ≥ {SIMILARITY_THRESHOLD}")
    return {"escalated": False}


async def escalate_node(state: ResolveState) -> dict:
    """
    Node 3a — Auto-escalation path (low similarity branch).
    Returns the full output dict immediately without calling any LLM.
    ~200ms path: embed (already done) + this no-LLM branch.
    """
    top_score = state["top_similarity"]
    output = {
        "classification": {
            "issue_type": "General / Unknown",
            "priority": "medium",
            "requires_escalation": True,
            "rationale": f"Out-of-domain query (similarity score: {top_score:.3f} < {SIMILARITY_THRESHOLD})",
        },
        "status": "escalated",
        "customer_response": (
            "Thank you for contacting support. Your inquiry requires specialized "
            "attention and has been forwarded directly to our human support team. "
            "A specialist will review your case and respond shortly."
        ),
        "internal_notes": (
            f"AUTO-ESCALATED: Query failed similarity gate. "
            f"Top score: {top_score:.3f} (threshold: {SIMILARITY_THRESHOLD})."
        ),
        "next_steps": [
            "Route to Human Tier-2 Support",
            "Manual review required",
            "Verify query is within supported domains",
        ],
        "citations": [],
        "requires_escalation": True,
        "rationale": f"Query relevance below threshold ({top_score:.3f} < {SIMILARITY_THRESHOLD})",
        "compliance_status": "skipped",
        "rewrite_count": 0,
        "top_similarity": top_score,
    }
    return {"output": output, "compliance_status": "skipped", "rewrite_count": 0}


async def triage_node(state: ResolveState) -> dict:
    """Node 3b — LLM classifies issue_type and priority."""
    prompt = f"""Analyze this customer support ticket and classify it.

Ticket: "{state['ticket_text']}"
Order context: {json.dumps(state['order_context'], indent=2)}

Issue type options: returns, shipping, payment, technical, account, other
Priority options: low, medium, high, urgent

Return ONLY this JSON (no other text):
{{"issue_type": "...", "priority": "...", "requires_escalation": false, "rationale": "..."}}"""

    raw = await chat(prompt, temperature=0.3, system_prompt=TRIAGE_SYSTEM_PROMPT)
    classification = safe_json(raw, {
        "issue_type": "other", "priority": "medium",
        "requires_escalation": False, "rationale": "",
    })
    logger.info(f"[triage] issue_type={classification.get('issue_type')} priority={classification.get('priority')}")
    return {"classification": classification}


async def resolution_node(state: ResolveState) -> dict:
    """Node 4 — LLM generates a policy-grounded, cited resolution."""
    policies = state["retrieved_chunks"]
    policy_text = "\n\n".join([f"[{p['citation']}]\n{p['text']}" for p in policies])
    order_ctx = dict(state["order_context"])
    # If called from rewrite loop, use rewrite instructions
    rewrite_instructions = state.get("rewrite_instructions") or order_ctx.pop("_rewrite_instructions", None)

    prompt = f"""Generate a customer support response for the ticket below.
You MUST only use the policy excerpts provided. Cite every claim.
{f'REWRITE INSTRUCTIONS: {rewrite_instructions}' if rewrite_instructions else ''}

Ticket: "{state['ticket_text']}"
Classification: {json.dumps(state['classification'])}
Order context: {json.dumps(order_ctx, indent=2)}

--- POLICY EXCERPTS ---
{policy_text}
--- END POLICIES ---

Return ONLY this JSON (no other text):
{{"customer_response": "...", "internal_notes": "...", "next_steps": ["..."], "citations": ["..."]}}"""

    raw = await chat(prompt, temperature=0.5, system_prompt=RESOLUTION_SYSTEM_PROMPT)
    resolution = safe_json(raw, {
        "customer_response": "Thank you. We'll respond shortly.",
        "internal_notes": "", "next_steps": [], "citations": [],
    })
    logger.info(f"[resolution] citations={resolution.get('citations', [])}")
    return {"resolution": resolution, "rewrite_instructions": ""}


async def compliance_node(state: ResolveState) -> dict:
    """
    Node 5 — LLM audits the resolution for groundedness and citation accuracy.
    Sets compliance dict and rewrite_count. Conditional edge decides what's next.
    """
    policies = state["retrieved_chunks"]
    resolution = state["resolution"]
    policy_text = "\n\n".join([f"[{p['citation']}]\n{p['text']}" for p in policies])

    prompt = f"""Audit this AI-generated customer support response for policy compliance.

Original ticket: "{state['ticket_text']}"

--- PROPOSED RESPONSE ---
{resolution.get('customer_response', '')}
Citations claimed: {json.dumps(resolution.get('citations', []))}
--- END RESPONSE ---

--- AVAILABLE POLICY EXCERPTS ---
{policy_text}
--- END POLICIES ---

Check:
1. Is every claim supported by the policy excerpts above?
2. Are all listed citations present in the policy excerpts?
3. Does the response make unsupported promises (amounts, dates, guarantees not in policies)?

Return ONLY this JSON (no other text):
{{
  "is_compliant": true,
  "issues_found": [],
  "unsupported_claims": [],
  "missing_citations": [],
  "sensitive_data_detected": false,
  "recommendation": "approve",
  "rewrite_instructions": ""
}}

Set "recommendation" to "approve" if compliant, "rewrite" if fixable, or "escalate" if too problematic."""

    raw = await chat(prompt, temperature=0.1, system_prompt=COMPLIANCE_SYSTEM_PROMPT)
    data = safe_json(raw, {
        "is_compliant": True, "issues_found": [], "unsupported_claims": [],
        "missing_citations": [], "sensitive_data_detected": False,
        "recommendation": "approve", "rewrite_instructions": "",
    })

    compliance = ComplianceResult(**data)
    rewrite_count = state.get("rewrite_count", 0)
    instructions = ""
    if not compliance.is_compliant and compliance.recommendation == "rewrite" and rewrite_count < MAX_REWRITE_ATTEMPTS:
        new_rewrite_count = rewrite_count + 1
        instructions = compliance.rewrite_instructions
    else:
        new_rewrite_count = rewrite_count

    logger.info(
        f"[compliance] is_compliant={compliance.is_compliant} "
        f"recommendation={compliance.recommendation} rewrite_count={new_rewrite_count}"
    )
    return {
        "compliance": data,
        "rewrite_count": new_rewrite_count,
        "rewrite_instructions": instructions,
    }


async def build_output_node(state: ResolveState) -> dict:
    """
    Terminal node for the happy path — assembles the final output dict
    from the accumulated state so the caller gets a uniform shape.
    """
    compliance_data = state.get("compliance", {})
    is_compliant = compliance_data.get("is_compliant", True)
    recommendation = compliance_data.get("recommendation", "approve")
    classification = state.get("classification", {})
    resolution = state.get("resolution", {})

    if is_compliant:
        compliance_status = "approved"
    elif recommendation == "escalate":
        compliance_status = "escalated"
    else:
        compliance_status = "needs_review"

    requires_escalation = (
        classification.get("requires_escalation", False)
        or recommendation == "escalate"
    )

    output = {
        "classification": classification,
        "status": "resolved",
        "customer_response": resolution.get("customer_response", ""),
        "internal_notes": resolution.get("internal_notes", ""),
        "next_steps": resolution.get("next_steps", []),
        "citations": resolution.get("citations", []),
        "requires_escalation": requires_escalation,
        "rationale": classification.get("rationale", ""),
        "compliance_status": compliance_status,
        "rewrite_count": state.get("rewrite_count", 0),
        "top_similarity": state.get("top_similarity", 0.0),
    }
    return {"output": output, "compliance_status": compliance_status}


# ---------------------------------------------------------------------------
# Conditional edge routing functions
# ---------------------------------------------------------------------------

def route_after_gate(state: ResolveState) -> str:
    """After gate_node: escalate if similarity too low, else proceed to triage."""
    return "escalate_node" if state["escalated"] else "triage_node"


def route_after_compliance(state: ResolveState) -> str:
    """
    After compliance_node: if non-compliant and rewriteable and instructions exist
    → loop back to resolution_node. Otherwise → build_output_node.
    """
    compliance_data = state.get("compliance", {})
    is_compliant = compliance_data.get("is_compliant", True)
    recommendation = compliance_data.get("recommendation", "approve")
    instructions = state.get("rewrite_instructions", "")

    if not is_compliant and recommendation == "rewrite" and instructions:
        rewrite_count = state.get("rewrite_count", 0)
        logger.warning(
            f"[route] Compliance failed — routing to rewrite "
            f"(attempt {rewrite_count}/{MAX_REWRITE_ATTEMPTS})"
        )
        return "resolution_node"

    return "build_output_node"


# ---------------------------------------------------------------------------
# Graph construction
# ---------------------------------------------------------------------------

def build_graph() -> StateGraph:
    """
    Compile the ResolveAI LangGraph StateGraph.

    Flow:
        START → retrieval → gate → {escalate | triage} → resolution → compliance
                                                                            │
                                                      ┌─────── rewrite ────┘
                                                      └─────── build_output → END
    """
    graph = StateGraph(ResolveState)

    # Register nodes
    graph.add_node("retrieval_node",    retrieval_node)
    graph.add_node("gate_node",         gate_node)
    graph.add_node("escalate_node",     escalate_node)
    graph.add_node("triage_node",       triage_node)
    graph.add_node("resolution_node",   resolution_node)
    graph.add_node("compliance_node",   compliance_node)
    graph.add_node("build_output_node", build_output_node)

    # Sequential edges
    graph.add_edge(START,              "retrieval_node")
    graph.add_edge("retrieval_node",   "gate_node")
    graph.add_edge("triage_node",      "resolution_node")
    graph.add_edge("resolution_node",  "compliance_node")
    graph.add_edge("escalate_node",    END)
    graph.add_edge("build_output_node", END)

    # Conditional edges
    graph.add_conditional_edges("gate_node",        route_after_gate)
    graph.add_conditional_edges("compliance_node",  route_after_compliance)

    return graph.compile()


# Compile once at module import — reused across all requests
_compiled_graph = build_graph()


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

async def run_resolution_pipeline(ticket_text: str, order_context: dict) -> dict:
    """
    Invoke the compiled LangGraph and return the flat result dict
    (same shape as orchestrator_simple.run_resolution_pipeline).
    """
    initial_state: ResolveState = {
        "ticket_text":    ticket_text,
        "order_context":  order_context,
        "retrieved_chunks": [],
        "top_similarity": 0.0,
        "escalated":      False,
        "classification": {},
        "resolution":     {},
        "compliance":     {},
        "rewrite_count":  0,
        "rewrite_instructions": "",
        "compliance_status": "",
        "output":         {},
    }
    final_state = await _compiled_graph.ainvoke(initial_state)
    return final_state["output"]


class SupportOrchestrator:
    def __init__(self):
        build_policy_index()

    async def resolve_ticket(self, ticket: TicketInput) -> FinalResolution:
        """
        Async entry point called from the FastAPI endpoint.
        Builds order context, runs the LangGraph pipeline, wraps in FinalResolution.
        """
        order_context = ticket.order_context.model_dump(mode="json") if ticket.order_context else {}
        order_context["customer"] = {
            "name": ticket.customer_name,
            "loyalty_tier": ticket.customer_tier.value,
        }
        order_context["ticket_id"] = ticket.ticket_id

        result = await run_resolution_pipeline(ticket.ticket_text, order_context)
        classification = result.get("classification", {})

        return FinalResolution(
            ticket_id=ticket.ticket_id,
            issue_type=classification.get("issue_type", "other"),
            priority=classification.get("priority", "medium"),
            customer_response=result.get("customer_response", ""),
            internal_notes=result.get("internal_notes", ""),
            actions_to_take=result.get("next_steps", []),
            citations=result.get("citations", []),
            compliance_status=result.get("compliance_status", "approved"),
            requires_escalation=result.get("requires_escalation", False),
            escalation_reason=result.get("rationale", ""),
            rewrite_count=result.get("rewrite_count", 0),
            top_similarity=result.get("top_similarity", 0.0),
        )

