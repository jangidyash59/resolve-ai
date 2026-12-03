"""
Orchestrator using Groq SDK directly (no CrewAI).
Uses Google Gemini for embeddings (reliable, free, production-ready).

Pipeline (4 active agents):
  1. Retrieval   — FAISS semantic search (Gemini embeddings)
  2. Gate        — Circuit breaker (similarity threshold)
  3. Triage      — LLM classifies issue type & priority
  4. Resolution  — LLM generates grounded, cited response
  5. Compliance  — LLM audits response for groundedness & citations

Features:
- Chunk overlap for better boundary coverage
- System prompts on all LLM calls for grounding
- Fully async pipeline (no blocking in event loop)
- Circuit breaker for hallucination prevention
- Semantic similarity threshold gating
- Auto-escalation for out-of-domain queries
- Compliance rewrite loop (max 1 retry)
"""
import asyncio
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path

import faiss
import numpy as np
from dotenv import load_dotenv
from groq import Groq
from google import genai
from google.genai import types as genai_types

from src.models import ComplianceResult, FinalResolution, TicketInput

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

load_dotenv()

# ============================================================================
# CONFIGURATION
# ============================================================================
# Similarity threshold for automatic escalation (L2-based metric: 0.0 - 1.0)
# Recommended range: 0.60 - 0.75
SIMILARITY_THRESHOLD = float(os.getenv("SIMILARITY_THRESHOLD", "0.60"))

# Chunking config (read from environment variables)
CHUNK_SIZE    = int(os.getenv("CHUNK_SIZE",    "800"))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "200"))

# Compliance rewrite limit (avoid infinite loops)
MAX_REWRITE_ATTEMPTS = 1

# System prompts — establish agent persona and grounding rules on every LLM call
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

# Configure Gemini API with new client
gemini_api_key = os.getenv("GEMINI_API_KEY")
gemini_client = None
if gemini_api_key:
    gemini_client = genai.Client(api_key=gemini_api_key)

groq_client = None
MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
EMBEDDING_MODEL = "gemini-embedding-001"  # Gemini embedding model (768-dim)
EMBEDDING_DIM = 768


def embed_text(text):
    """Embed one text with Gemini at EMBEDDING_DIM dims, L2-normalised."""
    response = gemini_client.models.embed_content(
        model=EMBEDDING_MODEL,
        contents=text,
        config=genai_types.EmbedContentConfig(output_dimensionality=EMBEDDING_DIM),
    )
    vec = np.asarray(response.embeddings[0].values, dtype="float32")
    norm = float(np.linalg.norm(vec))
    return (vec / norm).tolist() if norm > 0 else vec.tolist()

PROJECT_DIRECTORY = Path(__file__).resolve().parent.parent
POLICIES_DIRECTORY = PROJECT_DIRECTORY / "data" / "policies"
configured_faiss_directory = Path(os.getenv("VECTOR_STORE_PATH", "faiss_store"))
FAISS_DIRECTORY = configured_faiss_directory if configured_faiss_directory.is_absolute() else PROJECT_DIRECTORY / configured_faiss_directory
FAISS_INDEX_PATH = FAISS_DIRECTORY / "index.faiss"
FAISS_METADATA_PATH = FAISS_DIRECTORY / "metadata.json"

faiss_index = None
indexed_policies = []

def get_groq_client():
    global groq_client
    if groq_client is None:
        groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))
    return groq_client

def safe_json(text, fallback):
    try:
        return json.loads(text)
    except:
        match = re.search(r'(\{.*\}|\[.*\])', text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except:
                pass
        return fallback

async def chat(prompt, temperature=0.3, system_prompt=None):
    """
    Async LLM call via Groq SDK, run in a thread pool so the event loop stays free.
    Accepts an optional system_prompt for grounding / persona control.
    Strips markdown code fences from the response before returning.
    """
    client = get_groq_client()
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    def _blocking_call():
        response = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            temperature=temperature,
        )
        return response.choices[0].message.content or ""

    text = await asyncio.to_thread(_blocking_call)
    return re.sub(r"```(?:json)?", "", text).replace("```", "").strip()

def load_and_chunk_policy_documents():
    """
    Load all policy Markdown files, split by heading, then chunk by word count.
    Uses CHUNK_SIZE (800 words) and CHUNK_OVERLAP (200 words) so consecutive chunks
    share a 200-word window — preventing information loss at section boundaries.
    """
    all_policy_chunks = []
    policy_files = list(POLICIES_DIRECTORY.glob("*.md"))
    step = max(1, CHUNK_SIZE - CHUNK_OVERLAP)   # stride = 600 words

    for policy_file in policy_files:
        print(f"Reading: {policy_file.name}")
        with open(policy_file, "r") as f:
            content = f.read()
        sections = []
        current_heading = "Introduction"
        current_lines = []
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
                chunk_words = words[start:start + CHUNK_SIZE]
                chunk_text = " ".join(chunk_words)
                if chunk_text.strip():
                    policy_record = {
                        "id": f"{policy_file.stem}-section-{section_number}-chunk-{chunk_index}",
                        "source": policy_file.name,
                        "section": heading,
                        "text": chunk_text
                    }
                    all_policy_chunks.append(policy_record)
                    chunk_index += 1
                start += step

    print(f"\nCreated {len(all_policy_chunks)} policy chunks "
          f"(size={CHUNK_SIZE} words, overlap={CHUNK_OVERLAP} words, step={step} words).")
    return all_policy_chunks

def create_embeddings(texts):
    """
    Generates embeddings using the new google-genai library.
    Processes in batches with retry logic and timeout handling.
    """
    if not gemini_client:
        raise ValueError("GEMINI_API_KEY not set")
    
    embeddings = []
    is_list = isinstance(texts, list)
    text_list = texts if is_list else [texts]
    total = len(text_list)
    
    # Process in batches of 10 for better performance
    batch_size = 10
    for batch_start in range(0, total, batch_size):
        batch_end = min(batch_start + batch_size, total)
        batch_texts = text_list[batch_start:batch_end]
        
        if batch_start % 50 == 0 and batch_start > 0:
            print(f"  Embedded {batch_start}/{total} chunks...")
        
        # Process each text in the batch with retry logic
        for text in batch_texts:
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    embeddings.append(embed_text(text))
                    break  # Success, exit retry loop
                except Exception as e:
                    if attempt < max_retries - 1:
                        import time
                        wait_time = (attempt + 1) * 2  # Exponential backoff: 2s, 4s, 6s
                        logger.warning(f"Embedding attempt {attempt + 1} failed, retrying in {wait_time}s: {e}")
                        time.sleep(wait_time)
                    else:
                        logger.error(f"Failed to generate embedding after {max_retries} attempts: {e}")
                        raise
    
    print(f"  ✓ Completed {total}/{total} embeddings")
    return embeddings if is_list else embeddings[0]

def build_policy_index():
    """
    Load pre-built FAISS index or build if it doesn't exist.
    Optimized with caching and progress tracking.
    """
    global faiss_index, indexed_policies
    
    if FAISS_INDEX_PATH.exists() and FAISS_METADATA_PATH.exists():
        print("Loading pre-built FAISS index...")
        try:
            import time
            start_time = time.time()
            
            faiss_index = faiss.read_index(str(FAISS_INDEX_PATH))
            with open(FAISS_METADATA_PATH, "r") as f:
                saved_metadata = json.load(f)
            indexed_policies = saved_metadata.get("policies", [])
            
            load_time = time.time() - start_time
            print(f"✓ Loaded {len(indexed_policies)} policy vectors in {load_time:.2f}s")
            logger.info(f"FAISS index loaded: {len(indexed_policies)} vectors in {load_time:.2f}s")
            return
        except Exception as e:
            logger.error(f"Failed to load pre-built index: {e}")
            print(f"❌ Failed to load index: {e}")
            print("This is a CRITICAL ERROR on Render - the pre-built index should exist in git!")
            raise RuntimeError(f"FAISS index loading failed: {e}. Check if faiss_store/ is in git.")
    
    # Build index if it doesn't exist (should NOT happen on Render)
    logger.warning("Pre-built index not found! Building from scratch (this will take 3-5 minutes)")
    print("=" * 60)
    print("⚠️  WARNING: Building FAISS index from scratch")
    print("This should NOT happen on deployed instances!")
    print("The index should be pre-built and committed to git.")
    print("Building now will take 3-5 minutes and may timeout...")
    print("=" * 60)
    
    FAISS_DIRECTORY.mkdir(parents=True, exist_ok=True)
    
    try:
        import time
        build_start = time.time()
        
        current_policies = load_and_chunk_policy_documents()
        print(f"\nGenerating embeddings for {len(current_policies)} chunks...")
        print("(Using Gemini API with retry logic and rate limiting)")
        
        texts = [p["text"] for p in current_policies]
        embeddings = create_embeddings(texts)
        
        embedding_matrix = np.array(embeddings).astype("float32")
        dimension = embedding_matrix.shape[1]
        
        print(f"\nBuilding FAISS index ({dimension}-dimensional)...")
        faiss_index = faiss.IndexFlatL2(dimension)
        faiss_index.add(embedding_matrix)
        indexed_policies = current_policies
        
        # Save to disk
        print("Saving index to disk...")
        faiss.write_index(faiss_index, str(FAISS_INDEX_PATH))
        with open(FAISS_METADATA_PATH, "w") as f:
            json.dump({
                "policies": indexed_policies, 
                "embedding_model": EMBEDDING_MODEL,
                "created_at": datetime.now().isoformat()
            }, f)
        
        build_time = time.time() - build_start
        print(f"✓ FAISS index built in {build_time:.2f}s with {len(indexed_policies)} vectors.")
        logger.info(f"FAISS index built and saved: {len(indexed_policies)} vectors in {build_time:.2f}s")
        
    except Exception as e:
        logger.error(f"Failed to build FAISS index: {e}")
        print(f"\n❌ Error building index: {e}")
        print("\nTroubleshooting:")
        print("1. Check GEMINI_API_KEY is set in .env")
        print("2. Verify internet connection")
        print("3. Check Gemini API quota: https://aistudio.google.com/app/apikey")
        print("4. On Render: Ensure faiss_store/ is committed to git!")
        raise

async def search_policies(query, number_of_results=3):
    """
    Async semantic search: embeds the query via Gemini (in a thread pool),
    then queries the FAISS index and returns top-k chunks with similarity scores.
    Falls back to keyword search if the Gemini API call fails.
    """
    try:
        query_embedding = await asyncio.to_thread(embed_text, query)

        # Search FAISS index (pure numpy — negligible CPU, no I/O)
        query_vector = np.array([query_embedding]).astype("float32")
        distances, indices = faiss_index.search(query_vector, number_of_results)

        results = []
        for idx, distance in zip(indices[0], distances[0]):
            policy = indexed_policies[idx]
            similarity = float(1.0 / (1.0 + distance))
            results.append({
                "citation": f"{policy['source']} — {policy['section']}",
                "text": policy["text"],
                "similarity": round(similarity, 3)
            })

        if results:
            logger.debug(f"Semantic search: query='{query[:50]}...' top_score={results[0]['similarity']:.3f}")

        return results
    except Exception as e:
        logger.error(f"Semantic search error: {e}")
        return keyword_search_fallback(query, number_of_results)

def keyword_search_fallback(query, number_of_results=3):
    """Keyword-based fallback when semantic search fails."""
    if not indexed_policies:
        return []
    
    query_lower = query.lower()
    query_words = set(query_lower.split())
    
    scored = []
    for policy in indexed_policies:
        text_lower = policy["text"].lower()
        words = set(text_lower.split())
        
        matches = len(query_words.intersection(words))
        substring = 10 if query_lower in text_lower else 0
        score = matches + substring
        
        if score > 0:
            scored.append({
                "citation": f"{policy['source']} — {policy['section']}",
                "text": policy["text"],
                "similarity": round(min(score / 20.0, 0.9), 3)
            })
    
    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return scored[:number_of_results] if scored else [
        {
            "citation": f"{p['source']} — {p['section']}",
            "text": p["text"],
            "similarity": 0.5
        }
        for p in indexed_policies[:number_of_results]
    ]

async def triage_ticket(ticket_text, order_context):
    """Agent 3: classify issue type and priority via LLM."""
    prompt = f"""Analyze this customer support ticket and classify it.

Ticket: "{ticket_text}"
Order context: {json.dumps(order_context, indent=2)}

Issue type options: returns, shipping, payment, technical, account, other
Priority options: low, medium, high, urgent

Return ONLY this JSON (no other text):
{{"issue_type": "...", "priority": "...", "requires_escalation": false, "rationale": "..."}}"""

    raw = await chat(prompt, temperature=0.3, system_prompt=TRIAGE_SYSTEM_PROMPT)
    return safe_json(raw, {"issue_type": "other", "priority": "medium",
                           "requires_escalation": False, "rationale": ""})


async def generate_resolution(ticket_text, policies, order_context, classification):
    """Agent 4: generate a policy-grounded, cited resolution via LLM."""
    policy_text = "\n\n".join([f"[{p['citation']}]\n{p['text']}" for p in policies])
    prompt = f"""Generate a customer support response for the ticket below.
You MUST only use the policy excerpts provided. Cite every claim.

Ticket: "{ticket_text}"
Classification: {json.dumps(classification)}
Order context: {json.dumps(order_context, indent=2)}

--- POLICY EXCERPTS ---
{policy_text}
--- END POLICIES ---

Return ONLY this JSON (no other text):
{{"customer_response": "...", "internal_notes": "...", "next_steps": ["..."], "citations": ["..."]}}"""

    raw = await chat(prompt, temperature=0.5, system_prompt=RESOLUTION_SYSTEM_PROMPT)
    return safe_json(raw, {"customer_response": "Thank you. We'll respond shortly.",
                            "internal_notes": "", "next_steps": [], "citations": []})


async def compliance_check(ticket_text, policies, resolution):
    """
    Agent 5: audit the proposed resolution for groundedness and citation accuracy.
    Returns a ComplianceResult.  Runs only for non-escalated tickets.
    """
    policy_text = "\n\n".join([f"[{p['citation']}]\n{p['text']}" for p in policies])
    customer_response = resolution.get("customer_response", "")
    citations = resolution.get("citations", [])

    prompt = f"""Audit this AI-generated customer support response for policy compliance.

Original ticket: "{ticket_text}"

--- PROPOSED RESPONSE ---
{customer_response}
Citations claimed: {json.dumps(citations)}
--- END RESPONSE ---

--- AVAILABLE POLICY EXCERPTS ---
{policy_text}
--- END POLICIES ---

Check:
1. Is every claim in the response supported by the policy excerpts above?
2. Are all listed citations actually present in the policy excerpts?
3. Does the response make any unsupported promises (specific amounts, dates, or guarantees not in the policies)?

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
        "recommendation": "approve", "rewrite_instructions": ""
    })
    return ComplianceResult(**data)

async def run_resolution_pipeline(ticket_text, order_context):
    """
    Async 5-step agentic resolution pipeline.

    Step 1 — Retrieve  : FAISS semantic search → top-3 policy chunks
    Step 2 — Gate      : Circuit breaker (similarity < threshold → auto-escalate)
    Step 3 — Triage    : LLM classifies issue_type + priority
    Step 4 — Resolution: LLM generates grounded, cited customer response
    Step 5 — Compliance: LLM audits response; rewrites once if needed

    Returns a result dict consumed by SupportOrchestrator.resolve_ticket().
    The dict also carries 'top_similarity' so main.py can record metrics
    without a redundant second FAISS search.
    """
    # ── Step 1: Retrieve ────────────────────────────────────────────────────
    policies = await search_policies(ticket_text, 3)
    top_score = policies[0]["similarity"] if policies else 0.0

    # ── Step 2: Gate (Circuit Breaker) ──────────────────────────────────────
    if not policies or top_score < SIMILARITY_THRESHOLD:
        logger.warning(
            f"Circuit breaker triggered | "
            f"score={top_score:.3f} threshold={SIMILARITY_THRESHOLD} | "
            f"query='{ticket_text[:80]}...'"
        )
        return {
            "classification": {
                "issue_type": "General / Unknown",
                "priority": "medium",
                "requires_escalation": True,
                "rationale": f"Out-of-domain query (similarity score: {top_score:.3f} < {SIMILARITY_THRESHOLD})"
            },
            "status": "escalated",
            "customer_response": (
                "Thank you for contacting support. Your inquiry requires specialized "
                "attention and has been forwarded directly to our human support team. "
                "A specialist will review your case and respond shortly."
            ),
            "internal_notes": (
                f"AUTO-ESCALATED: Query failed semantic similarity threshold. "
                f"Top policy match score: {top_score:.3f} (threshold: {SIMILARITY_THRESHOLD}). "
                f"This indicates the query may be outside our knowledge base coverage."
            ),
            "next_steps": [
                "Route to Human Tier-2 Support",
                "Manual review required",
                "Verify query is within supported domains"
            ],
            "citations": [],
            "requires_escalation": True,
            "rationale": f"Query relevance below threshold ({top_score:.3f} < {SIMILARITY_THRESHOLD})",
            "compliance_status": "skipped",
            "rewrite_count": 0,
            "top_similarity": top_score,
        }

    logger.info(
        f"Similarity check passed | "
        f"score={top_score:.3f} threshold={SIMILARITY_THRESHOLD} | "
        f"proceeding to LLM"
    )

    # ── Step 3: Triage ───────────────────────────────────────────────────────
    classification = await triage_ticket(ticket_text, order_context)

    # ── Step 4: Resolution ───────────────────────────────────────────────────
    resolution = await generate_resolution(ticket_text, policies, order_context, classification)

    # ── Step 5: Compliance ───────────────────────────────────────────────────
    rewrite_count = 0
    compliance = await compliance_check(ticket_text, policies, resolution)

    if not compliance.is_compliant and compliance.recommendation == "rewrite" \
            and rewrite_count < MAX_REWRITE_ATTEMPTS:
        logger.warning(
            f"Compliance failed — rewriting | "
            f"issues={compliance.issues_found} | "
            f"unsupported={compliance.unsupported_claims}"
        )
        # Inject rewrite instructions into next resolution call
        rewrite_ctx = dict(order_context)
        rewrite_ctx["_rewrite_instructions"] = compliance.rewrite_instructions
        resolution = await generate_resolution(ticket_text, policies, rewrite_ctx, classification)
        rewrite_count += 1
        compliance = await compliance_check(ticket_text, policies, resolution)

    compliance_status = (
        "approved" if compliance.is_compliant
        else ("escalated" if compliance.recommendation == "escalate" else "needs_review")
    )

    requires_escalation = (
        classification.get("requires_escalation", False)
        or compliance.recommendation == "escalate"
    )

    return {
        "classification": classification,
        "status": "resolved",
        "customer_response": resolution.get("customer_response", ""),
        "internal_notes": resolution.get("internal_notes", ""),
        "next_steps": resolution.get("next_steps", []),
        "citations": resolution.get("citations", []),
        "requires_escalation": requires_escalation,
        "rationale": classification.get("rationale", ""),
        "compliance_status": compliance_status,
        "rewrite_count": rewrite_count,
        "top_similarity": top_score,
    }


class SupportOrchestrator:
    def __init__(self):
        build_policy_index()

    async def resolve_ticket(self, ticket):
        """
        Async entry point called from the FastAPI endpoint.
        Builds order context, runs the async pipeline, wraps result in FinalResolution.
        """
        order_context = ticket.order_context.model_dump(mode="json") if ticket.order_context else {}
        order_context["customer"] = {
            "name": ticket.customer_name,
            "loyalty_tier": ticket.customer_tier.value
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
