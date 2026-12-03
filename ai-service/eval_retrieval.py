"""
Retrieval accuracy evaluation — measures Recall@k of the production retrieval
path (Gemini 768-dim embeddings + FAISS IndexFlatL2) on a labelled set of
in-domain customer questions (eval/retrieval_eval_set.json).

A question counts as a hit when a correct policy file (and, for the stricter
section-level metric, a correct section) appears in the top-k results.

Needs GEMINI_API_KEY (one embedding call per question). Run:
    python eval_retrieval.py            # k = 3
    python eval_retrieval.py --k 1
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from src import orchestrator_langgraph as orch  # noqa: E402

EVAL_SET = Path(__file__).parent / "eval" / "retrieval_eval_set.json"


def _fail_instead_of_fallback(query, k=3):
    # Keyword fallback would silently score a degraded path; refuse instead.
    raise RuntimeError("Semantic search failed (Gemini/FAISS); refusing to evaluate the keyword fallback.")


def section_matches(citation: str, prefixes: list[str]) -> bool:
    section = citation.split(" — ", 1)[1] if " — " in citation else citation
    return any(section.startswith(p + " ") for p in prefixes)


async def evaluate(k: int) -> dict:
    items = json.loads(EVAL_SET.read_text())["items"]
    doc_hits = sec_hits = top1_hits = 0
    rows = []
    for item in items:
        results = await orch.search_policies(item["q"], k)
        cites = [r["citation"] for r in results]
        files = [c.split(" — ", 1)[0] for c in cites]
        doc_hit = any(f in item["files"] for f in files)
        sec_hit = any(
            f in item["files"] and section_matches(c, item["sections"]) for f, c in zip(files, cites)
        )
        top1 = bool(files) and files[0] in item["files"]
        doc_hits += doc_hit
        sec_hits += sec_hit
        top1_hits += top1
        rows.append((doc_hit, sec_hit, item["q"], cites[0] if cites else "-", results[0]["similarity"] if results else 0))
    n = len(items)
    return {"n": n, "k": k, "doc_recall": doc_hits / n, "section_recall": sec_hits / n,
            "top1_doc_accuracy": top1_hits / n, "rows": rows}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=int, default=3)
    args = parser.parse_args()

    orch.build_policy_index()
    orch.keyword_search_fallback = _fail_instead_of_fallback

    res = asyncio.run(evaluate(args.k))
    print(f"\n{'doc':>4} {'sec':>4}  {'score':>5}  question  →  top result")
    for doc_hit, sec_hit, q, top, score in res["rows"]:
        print(f"{'✓' if doc_hit else '✗':>4} {'✓' if sec_hit else '✗':>4}  {score:5.3f}  {q[:60]}  →  {top[:55]}")
    print(f"\nQuestions: {res['n']}   k = {res['k']}")
    print(f"Recall@{res['k']} (correct policy document in top {res['k']}): {res['doc_recall']:.1%}")
    print(f"Recall@{res['k']} (correct section in top {res['k']}):         {res['section_recall']:.1%}")
    print(f"Top-1 document accuracy:                          {res['top1_doc_accuracy']:.1%}")


if __name__ == "__main__":
    main()
