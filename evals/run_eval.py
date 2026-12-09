"""Honest SmartOnboard evaluation.

    python evals/run_eval.py --mode keyless --check-snapshot
    python evals/run_eval.py --mode live --require-live
    python evals/run_eval.py --mode replay

Keyless mode never calls a model provider. It clones pinned commits, refuses
to put gold paths in the prompt, and scores whether cited lines contain the
answer. ``--mock`` is an alias of keyless mode; it does not inject answers.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import load_settings
from core.llm import active_model_name, get_client
from core.logging_setup import configure_logging
from core.agent import run_agent
from core.local_embed import LOCAL_EMBED_MODEL, passage_embed, query_embed
from core.rag import RAGIndex
from evals.harness import (
    RECORDINGS_DIR,
    evaluation_inputs,
    load_cases,
    load_repos,
    run_keyless,
    write_snapshot,
    check_snapshot,
)
from evals.checkout import ensure_checkout
from evals.score import score_prediction, verify_gold


def _print_report(report: dict) -> None:
    questions = report["questions"]
    print("=" * 72)
    print(f"protocol {report['protocol']}  questions {questions}  repos {report['repos']}")
    print(f"embedder {report['embedder']} dim {report['embed_dim']}  precise <= {report['precise_max_lines']} lines")
    reranker = report.get("reranker") or {}
    if reranker:
        print(
            f"reranker {reranker.get('model')} kept={reranker.get('kept')} "
            f"span {reranker.get('span_hits')}/{questions}"
        )
    print("-" * 72)
    print(f"{'system':<24} {'span':>10} {'precise':>10} {'file':>10}")
    for name, stats in report["systems"].items():
        print(
            f"{name:<24} {stats['span_hits']:>4}/{questions:<5} "
            f"{stats['precise_hits']:>4}/{questions:<5} {stats['file_hits']:>4}/{questions:<5}"
        )
    print("-" * 72)
    print(f"llm_agent: {report['llm_agent']['status']}")
    print(report["llm_agent"]["reason"])
    print("=" * 72)


def _run_live(cache_root: Path) -> int:
    settings = load_settings()
    if not settings.provider_configured or settings.llm_provider == "mock":
        print("LLM agent not measured: no usable provider key.")
        print("Set LLM_PROVIDER and a usable OPENAI_API_KEY, ANTHROPIC_API_KEY, or OPENROUTER_API_KEY.")
        return 2
    repos = {repo["id"]: repo for repo in load_repos()}
    cases = load_cases()
    client = get_client()
    model = active_model_name(client)
    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    index_root = cache_root.parent / "eval_indexes"
    print(f"live agent provider={settings.llm_provider} model={model}")
    print(f"The index uses {LOCAL_EMBED_MODEL}. Hashing is not used for this run.")
    print("Recordings are written for replay. This command does not update the keyless snapshot.")
    indexes = {}
    for case in cases:
        repo = repos[case["repo_id"]]
        checkout = ensure_checkout(repo, cache_root)
        verify_gold(checkout, case)
        if repo["id"] not in indexes:
            rag = RAGIndex(f"{repo['url']}@{repo['commit']}#{LOCAL_EMBED_MODEL}", cache_root=str(index_root))
            rag.build(str(checkout), embed_fn=passage_embed)
            rag.query_embed = query_embed
            indexes[repo["id"]] = rag
        inputs = evaluation_inputs(repo, checkout)
        started = time.perf_counter()
        result = run_agent(
            question=case["question"],
            repo_path=inputs["repo_path"],
            analysis=inputs["analysis"],
            rag=indexes[repo["id"]],
            llm=client,
        )
        recording = {
            "id": case["id"],
            "repo_id": case["repo_id"],
            "commit": repo["commit"],
            "provider": settings.llm_provider,
            "model": result.get("model") or model,
            "question": case["question"],
            "answer": result.get("answer") or "",
            "cited_spans": result.get("cited_spans") or [],
            "steps": result.get("steps") or 0,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "tokens_in": (result.get("usage") or {}).get("in", 0),
            "tokens_out": (result.get("usage") or {}).get("out", 0),
            "cost_usd": result.get("cost_usd"),
            "step_trace": result.get("step_trace") or [],
        }
        scored = score_prediction(checkout, case["evidence"], recording["cited_spans"])
        recording_path = RECORDINGS_DIR / f"{case['id']}.json"
        recording_path.write_text(json.dumps(recording, indent=2) + "\n", encoding="utf-8")
        print(
            f"{case['id']}: span={scored['span_hit']} precise={scored['precise_hit']} "
            f"steps={recording['steps']} latency_ms={recording['latency_ms']} cost_usd={recording['cost_usd']}"
        )
    return 0


def _run_replay(cache_root: Path) -> int:
    recordings = sorted(path for path in RECORDINGS_DIR.glob("*.json") if path.is_file())
    if not recordings:
        print("LLM agent not measured: evals/recordings has no JSON traces.")
        print("Run --mode live with a provider key to record one. Replay recomputes scores from the pinned files.")
        return 0
    repos = {repo["id"]: repo for repo in load_repos()}
    cases = {case["id"]: case for case in load_cases()}
    span_hits = 0
    for path in recordings:
        recording = json.loads(path.read_text(encoding="utf-8"))
        case = cases.get(recording.get("id"))
        if not case:
            print(f"{path.name}: unknown question id, skipped")
            continue
        repo = repos[case["repo_id"]]
        if recording.get("commit") and recording["commit"] != repo["commit"]:
            print(f"{case['id']}: recording commit does not match the pinned commit, skipped")
            continue
        checkout = ensure_checkout(repo, cache_root)
        verify_gold(checkout, case)
        scored = score_prediction(checkout, case["evidence"], recording.get("cited_spans") or [])
        span_hits += int(scored["span_hit"])
        print(f"{case['id']}: span={scored['span_hit']} precise={scored['precise_hit']} file={scored['file_hit']}")
    print(f"replay span hits {span_hits}/{len(recordings)} (recomputed, not copied from the recording)")
    return 0


def main(argv: list | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description="SmartOnboard honest evaluation")
    parser.add_argument("--mode", choices=["keyless", "live", "replay"], default="keyless")
    parser.add_argument("--mock", action="store_true", help="Alias of --mode keyless. Does not inject gold files.")
    parser.add_argument("--write-snapshot", action="store_true")
    parser.add_argument("--check-snapshot", action="store_true")
    parser.add_argument("--require-live", action="store_true")
    parser.add_argument("--cache-root", default=None)
    args = parser.parse_args(argv)
    mode = "keyless" if args.mock else args.mode
    if args.mock:
        print("--mock is keyless mode. It does not insert answer files into the prompt.")

    cache_root = Path(args.cache_root) if args.cache_root else (ROOT / ".smartonboard_cache" / "eval_repos")
    if mode == "live":
        code = _run_live(cache_root)
        if code != 0 and not args.require_live:
            return 0
        return code
    if mode == "replay":
        return _run_replay(cache_root)

    started = time.perf_counter()
    report = run_keyless(cache_root=cache_root)
    _print_report(report)
    print(f"elapsed_s {time.perf_counter() - started:.1f} (not part of the snapshot)")
    if args.write_snapshot:
        write_snapshot(report)
        print("wrote evals/keyless_snapshot.json")
    if args.check_snapshot:
        check_snapshot(report)
        print("snapshot matches this run")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"eval failed: {exc}", file=sys.stderr)
        sys.exit(1)
