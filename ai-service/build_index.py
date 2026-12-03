"""
Build script — Initialize the FAISS vector store from policy documents.
Run this once before first use, or whenever policy documents change.
Uses the LangGraph orchestrator (orchestrator_langgraph.py).
"""

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from dotenv import load_dotenv
load_dotenv()

from src.orchestrator_langgraph import build_policy_index, search_policies


def build():
    """Build the FAISS vector store from policy documents."""
    print("=" * 60)
    print("  ResolveAI — Policy Vector Store Builder")
    print("=" * 60)
    print()

    if not os.getenv("GROQ_API_KEY"):
        raise ValueError("GROQ_API_KEY is not set. Add it to your .env file.")
    if not os.getenv("GEMINI_API_KEY"):
        raise ValueError("GEMINI_API_KEY is not set. Add it to your .env file.")

    build_policy_index()

    # Quick validation search
    print("\nQuick search test: 'return policy for damaged items'")
    results = asyncio.run(search_policies("return policy for damaged items", 3))
    for i, r in enumerate(results, 1):
        print(f"  {i}. [{r['citation']}] — score: {r['similarity']:.3f}")

    print("\n✓ Vector store built successfully!")


if __name__ == "__main__":
    build()
