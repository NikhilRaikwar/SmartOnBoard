"""Honest evaluation driver.

Keyless mode clones each pinned commit, checks that the gold spans are really
in those files, and scores baselines that never see the gold. The structural
prompt given to an agent lists the language and the repository URL only.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.agent import build_grounding_message, parse_cited_spans
from core.analyzer_real import summarize_for_question
from core.local_embed import (
    LOCAL_EMBED_DIM,
    LOCAL_EMBED_MODEL,
    LOCAL_RERANK_MODEL,
    keep_reranker,
    passage_embed,
    query_embed,
    rerank_scores,
)
from core.rag import RAGIndex
from evals.baselines import build_line_index, chunk_citations, grep_citations
from evals.checkout import ensure_checkout
from evals.score import PRECISE_MAX_LINES, score_prediction, verify_gold


ROOT = Path(__file__).resolve().parents[1]
REPOS_PATH = ROOT / "evals" / "repos.json"
CASES_PATH = ROOT / "evals" / "qa_golden.jsonl"
SNAPSHOT_PATH = ROOT / "evals" / "keyless_snapshot.json"
RECORDINGS_DIR = ROOT / "evals" / "recordings"

GREP_K = 5
RETRIEVAL_K = 8
RERANK_POOL = 24
PROTOCOL = "span-contains-v1"
SYSTEMS = ("deterministic_summary", "grep", "keyword_rag", "hybrid_rag_keyless")


class LeakError(RuntimeError):
    pass


def load_repos() -> List[Dict[str, Any]]:
    return json.loads(REPOS_PATH.read_text(encoding="utf-8"))


def load_cases() -> List[Dict[str, Any]]:
    cases = []
    with CASES_PATH.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    return cases


def structural_analysis(repo: Dict[str, Any]) -> Dict[str, Any]:
    """Context that is safe to show a model. It contains no gold paths."""
    return {
        "repo_url": repo["url"],
        "repo_name": repo["id"],
        "tech_stack": {"languages": [repo["language"]], "frameworks": [], "package_managers": []},
        "structure": {"entry_points": [], "directories": [], "test_files": [], "config_files": []},
        "setup": {"commands": [], "scripts": []},
        "key_files": [],
        "snippets": {},
    }


def assert_no_answer_leak(repo: Dict[str, Any], cases: List[Dict[str, Any]]) -> None:
    analysis = structural_analysis(repo)
    blob = build_grounding_message(analysis) + "\n" + json.dumps(analysis, sort_keys=True)
    for case in cases:
        for evidence in case.get("evidence") or []:
            path = evidence["path"]
            if path and path in blob:
                raise LeakError(f"{case['id']}: gold path {path} is in the agent context")
            for needle in evidence.get("must_contain") or []:
                if needle in blob:
                    raise LeakError(f"{case['id']}: gold text is in the agent context")


def evaluation_inputs(repo: Dict[str, Any], checkout: Path) -> Dict[str, Any]:
    return {"repo_path": str(checkout), "analysis": structural_analysis(repo)}


def _summary_predictions(repo: Dict[str, Any], question: str) -> List[Dict[str, Any]]:
    answer = summarize_for_question(structural_analysis(repo), question)
    return parse_cited_spans(answer)


def _rerank(question: str, chunks: List[Dict[str, Any]], k: int) -> List[Dict[str, Any]]:
    if not chunks:
        return []
    scores = rerank_scores(question, [item.get("text") or "" for item in chunks])
    ordered = sorted(zip(scores, chunks), key=lambda pair: (-pair[0], pair[1].get("path") or "", pair[1].get("start_line") or 0))
    return [item for _score, item in ordered[:k]]


def run_keyless(cache_root: Optional[Path] = None, echo: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Clone, verify gold, and score the keyless systems. Does not call a chat model."""
    log = echo or print
    probe = passage_embed(["dimension probe"])
    embed_dim = len(probe[0]) if probe else 0
    if embed_dim <= 0:
        raise RuntimeError(f"{LOCAL_EMBED_MODEL} returned an empty vector. Refusing the hashing fallback.")
    log(f"embedder {LOCAL_EMBED_MODEL} dim {embed_dim}")
    log(f"reranker {LOCAL_RERANK_MODEL} pool {RERANK_POOL}")
    repos = {repo["id"]: repo for repo in load_repos()}
    cases = load_cases()
    unknown = sorted({case["repo_id"] for case in cases if case["repo_id"] not in repos})
    if unknown:
        raise RuntimeError(f"Questions reference unknown repos: {unknown}")

    cache = cache_root or (ROOT / ".smartonboard_cache" / "eval_repos")
    index_root = cache.parent / "eval_indexes"
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for case in cases:
        grouped[case["repo_id"]].append(case)

    case_rows = []
    for repo_id in sorted(grouped):
        repo = repos[repo_id]
        log(f"checkout {repo_id} @ {repo['commit'][:12]}")
        checkout = ensure_checkout(repo, cache)
        assert_no_answer_leak(repo, grouped[repo_id])
        for case in grouped[repo_id]:
            verify_gold(checkout, case)
        line_index = build_line_index(checkout)
        rag = RAGIndex(
            f"{repo['url']}@{repo['commit']}#{LOCAL_EMBED_MODEL}",
            cache_root=str(index_root),
        )
        count = rag.build(str(checkout), embed_fn=passage_embed)
        rag.query_embed = query_embed
        log(f"indexed {repo_id}: {count} chunks, {len(line_index)} lines, {len(grouped[repo_id])} questions")
        inputs = evaluation_inputs(repo, checkout)
        if Path(inputs["repo_path"]).resolve() == ROOT.resolve():
            raise RuntimeError("Eval tried to read the SmartOnboard repository instead of the target checkout")

        for case in grouped[repo_id]:
            evidence = case["evidence"]
            summary = score_prediction(checkout, evidence, _summary_predictions(repo, case["question"]))
            grep = score_prediction(checkout, evidence, grep_citations(case["question"], line_index, k=GREP_K))
            keyword = score_prediction(
                checkout,
                evidence,
                chunk_citations(rag.keyword_search(case["question"], k=RETRIEVAL_K), RETRIEVAL_K),
            )
            fused = rag.hybrid_search(case["question"], k=RERANK_POOL, embed_fn=query_embed)
            hybrid = score_prediction(checkout, evidence, chunk_citations(fused, RETRIEVAL_K))
            reranked = score_prediction(checkout, evidence, chunk_citations(_rerank(case["question"], fused, RETRIEVAL_K), RETRIEVAL_K))
            case_rows.append(
                {
                    "id": case["id"],
                    "repo_id": repo_id,
                    "summary_span": summary["span_hit"],
                    "summary_precise": summary["precise_hit"],
                    "summary_file": summary["file_hit"],
                    "grep_span": grep["span_hit"],
                    "grep_precise": grep["precise_hit"],
                    "grep_file": grep["file_hit"],
                    "keyword_span": keyword["span_hit"],
                    "keyword_precise": keyword["precise_hit"],
                    "keyword_file": keyword["file_hit"],
                    "hybrid_span": hybrid["span_hit"],
                    "hybrid_precise": hybrid["precise_hit"],
                    "hybrid_file": hybrid["file_hit"],
                    "rerank_span": reranked["span_hit"],
                    "rerank_precise": reranked["precise_hit"],
                    "rerank_file": reranked["file_hit"],
                }
            )
            flags = " ".join(
                name
                for name, hit in (
                    ("summary", summary["span_hit"]),
                    ("grep", grep["span_hit"]),
                    ("keyword", keyword["span_hit"]),
                    ("hybrid", hybrid["span_hit"]),
                    ("rerank", reranked["span_hit"]),
                )
                if hit
            )
            log(f"  {case['id']}: {flags or 'miss'}")

    return build_report(case_rows, repos, embed_dim=embed_dim)


def build_report(
    case_rows: List[Dict[str, Any]],
    repos: Dict[str, Dict[str, Any]],
    embed_dim: int = LOCAL_EMBED_DIM,
) -> Dict[str, Any]:
    case_rows = sorted(case_rows, key=lambda row: row["id"])
    questions = len(case_rows)

    def hits(key: str) -> int:
        return sum(1 for row in case_rows if row[key])

    systems = {
        "deterministic_summary": _system_block("summary", hits, k=None),
        "grep": _system_block("grep", hits, k=GREP_K),
        "keyword_rag": _system_block("keyword", hits, k=RETRIEVAL_K),
        "hybrid_rag_keyless": _system_block("hybrid", hits, k=RETRIEVAL_K),
    }
    rerank_span = hits("rerank_span") if case_rows and "rerank_span" in case_rows[0] else 0
    hybrid_span = systems["hybrid_rag_keyless"]["span_hits"]
    kept = keep_reranker(hybrid_span, rerank_span)
    if kept:
        systems["hybrid_rag_rerank"] = _system_block("rerank", hits, k=RETRIEVAL_K)
    by_repo = {}
    for repo_id in sorted({row["repo_id"] for row in case_rows}):
        rows = [row for row in case_rows if row["repo_id"] == repo_id]
        by_repo[repo_id] = {
            "language": repos[repo_id]["language"],
            "questions": len(rows),
            "summary_span": sum(1 for row in rows if row["summary_span"]),
            "grep_span": sum(1 for row in rows if row["grep_span"]),
            "keyword_span": sum(1 for row in rows if row["keyword_span"]),
            "hybrid_span": sum(1 for row in rows if row["hybrid_span"]),
        }
    return {
        "protocol": PROTOCOL,
        "questions": questions,
        "repos": len(by_repo),
        "languages": sorted({repos[repo_id]["language"] for repo_id in by_repo}),
        "precise_max_lines": PRECISE_MAX_LINES,
        "embedder": LOCAL_EMBED_MODEL,
        "embed_dim": embed_dim,
        "reranker": {
            "model": LOCAL_RERANK_MODEL,
            "pool": RERANK_POOL,
            "span_hits": rerank_span,
            "precise_hits": hits("rerank_precise") if case_rows and "rerank_precise" in case_rows[0] else 0,
            "file_hits": hits("rerank_file") if case_rows and "rerank_file" in case_rows[0] else 0,
            "kept": kept,
            "reason": (
                "Span hits beat hybrid retrieval, so the reranked list is a reported system."
                if kept
                else "Span hits did not beat hybrid retrieval, so the reranker is not a reported system."
            ),
        },
        "dataset_sha256": hashlib.sha256(CASES_PATH.read_bytes()).hexdigest(),
        "repos_sha256": hashlib.sha256(REPOS_PATH.read_bytes()).hexdigest(),
        "llm_agent": {
            "status": "not_measured",
            "reason": (
                "Keyless mode does not call a model. A live run needs a usable "
                "OPENAI_API_KEY, ANTHROPIC_API_KEY, or OPENROUTER_API_KEY and is not part of this snapshot."
            ),
        },
        "systems": systems,
        "by_repo": by_repo,
        "cases": case_rows,
    }


def _system_block(prefix: str, hits, k: Optional[int]) -> Dict[str, Any]:
    block = {
        "span_hits": hits(f"{prefix}_span"),
        "precise_hits": hits(f"{prefix}_precise"),
        "file_hits": hits(f"{prefix}_file"),
        "k": k,
    }
    return block


def write_snapshot(report: Dict[str, Any], path: Path = SNAPSHOT_PATH) -> None:
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def check_snapshot(report: Dict[str, Any], path: Path = SNAPSHOT_PATH) -> None:
    if not path.exists():
        raise RuntimeError(f"Missing snapshot at {path}. Run with --write-snapshot after a real keyless run.")
    saved = json.loads(path.read_text(encoding="utf-8"))
    if saved != report:
        raise RuntimeError("Keyless eval does not match evals/keyless_snapshot.json")
