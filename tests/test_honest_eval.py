"""Scorer, leak checks, and dataset shape. These tests do not call a model or clone."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from core.agent import build_grounding_message, parse_cited_spans, run_agent
from core.llm import MockProvider
from evals.harness import load_cases, load_repos, structural_analysis
from evals.score import score_prediction


ROOT = Path(__file__).resolve().parents[1]
# Split so this file does not itself contain the withdrawn figure.
_WITHDRAWN = "93" + ".3"


def test_span_contains_requires_the_answer_text(tmp_path: Path):
    source = tmp_path / "src" / "app.py"
    source.parent.mkdir(parents=True)
    source.write_text("class Flask(App):\n    pass\n", encoding="utf-8")
    evidence = [
        {"path": "src/app.py", "start_line": 1, "end_line": 1, "must_contain": ["class Flask(App):"]}
    ]
    path_only = score_prediction(tmp_path, evidence, [{"path": "src/app.py", "start_line": None, "end_line": None}])
    assert path_only["file_hit"] and not path_only["span_hit"]
    wrong_line = score_prediction(tmp_path, evidence, [{"path": "src/app.py", "start_line": 2, "end_line": 2}])
    assert not wrong_line["span_hit"]
    exact = score_prediction(tmp_path, evidence, [{"path": "src/app.py", "start_line": 1, "end_line": 1}])
    assert exact["span_hit"] and exact["precise_hit"]


def test_long_citation_is_not_precise(tmp_path: Path):
    lines = ["class Flask(App):"] + ["    x = 1"] * 100
    source = tmp_path / "app.py"
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    evidence = [{"path": "app.py", "start_line": 1, "end_line": 1, "must_contain": ["class Flask(App):"]}]
    scored = score_prediction(tmp_path, evidence, [{"path": "app.py", "start_line": 1, "end_line": 100}])
    assert scored["span_hit"] and not scored["precise_hit"]


def test_parser_reads_backtick_and_bare_spans():
    spans = parse_cited_spans("See `src/flask/app.py:81-90` and also lib/response.js:250.")
    found = {(item["path"], item["start_line"], item["end_line"]) for item in spans}
    assert ("src/flask/app.py", 81, 90) in found
    assert ("lib/response.js", 250, 250) in found


def test_touched_file_is_not_a_cited_span(tmp_path: Path):
    (tmp_path / "a.py").write_text("class Flask(App):\n", encoding="utf-8")
    script = [
        {"tool_calls": [{"name": "read_file", "args": {"path": "a.py"}}]},
        {"final": "I looked around."},
    ]
    result = run_agent(
        question="Where is Flask?",
        repo_path=str(tmp_path),
        analysis={"repo_url": "https://example.test/repo", "key_files": [], "tech_stack": {}, "structure": {}},
        llm=MockProvider(script=script),
    )
    assert "a.py" in result["citations"]
    assert result["cited_spans"] == []
    assert result["cost_usd"] == 0.0
    assert result["model"] == "mock-deterministic"
    assert len(result["step_trace"]) == 1


def test_cited_span_comes_from_the_answer(tmp_path: Path):
    (tmp_path / "a.py").write_text("class Flask(App):\n", encoding="utf-8")
    script = [
        {"tool_calls": [{"name": "read_file", "args": {"path": "a.py"}}]},
        {"final": "The class is at `a.py:1-1`."},
    ]
    result = run_agent(
        question="Where is Flask?",
        repo_path=str(tmp_path),
        analysis={"repo_url": "https://example.test/repo", "key_files": []},
        llm=MockProvider(script=script),
    )
    assert result["cited_spans"][0]["path"] == "a.py"
    assert result["cited_spans"][0]["start_line"] == 1
    scored = score_prediction(
        tmp_path,
        [{"path": "a.py", "start_line": 1, "end_line": 1, "must_contain": ["class Flask(App):"]}],
        result["cited_spans"],
    )
    assert scored["span_hit"]


def test_wrong_citation_fails_even_if_the_file_was_read(tmp_path: Path):
    (tmp_path / "a.py").write_text("class Flask(App):\n", encoding="utf-8")
    (tmp_path / "other.txt").write_text("nothing\n", encoding="utf-8")
    script = [
        {"tool_calls": [{"name": "read_file", "args": {"path": "a.py"}}]},
        {"final": "See `other.txt:1-1`."},
    ]
    result = run_agent(
        question="Where is Flask?",
        repo_path=str(tmp_path),
        analysis={"repo_url": "https://example.test/repo", "key_files": []},
        llm=MockProvider(script=script),
    )
    scored = score_prediction(
        tmp_path,
        [{"path": "a.py", "start_line": 1, "end_line": 1, "must_contain": ["class Flask(App):"]}],
        result["cited_spans"],
    )
    assert not scored["span_hit"]
    assert not scored["file_hit"]


def test_dataset_is_large_and_does_not_leak_into_the_prompt():
    repos = load_repos()
    cases = load_cases()
    assert len(repos) >= 8
    assert len(cases) >= 50
    languages = {repo["language"] for repo in repos}
    assert len(languages) >= 6
    assert len({case["id"] for case in cases}) == len(cases)
    repo_ids = {repo["id"] for repo in repos}
    by_repo = {repo["id"]: repo for repo in repos}
    for repo in repos:
        assert re.fullmatch(r"[0-9a-f]{40}", repo["commit"])
        analysis = structural_analysis(repo)
        blob = build_grounding_message(analysis) + json.dumps(analysis)
        assert analysis["key_files"] == []
        assert analysis["structure"]["entry_points"] == []
        for case in cases:
            if case["repo_id"] != repo["id"]:
                continue
            assert case["repo_id"] in repo_ids
            for evidence in case["evidence"]:
                assert evidence["path"] not in case["question"]
                assert evidence["path"] not in blob
                for needle in evidence["must_contain"]:
                    assert needle not in case["question"]
                    assert needle not in blob
        assert by_repo[repo["id"]]["language"]


def test_harness_source_does_not_copy_an_answer_key():
    text = (ROOT / "evals" / "harness.py").read_text(encoding="utf-8")
    text += (ROOT / "evals" / "run_eval.py").read_text(encoding="utf-8")
    assert "must_cite" not in text


def test_readme_reports_only_the_snapshot():
    snapshot_path = ROOT / "evals" / "keyless_snapshot.json"
    assert snapshot_path.exists(), "run python evals/run_eval.py --mode keyless --write-snapshot"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert _WITHDRAWN not in readme
    assert snapshot["llm_agent"]["status"] == "not_measured"
    assert "not measured" in readme.lower()
    assert snapshot["protocol"] in readme
    questions = snapshot["questions"]
    for name, stats in snapshot["systems"].items():
        matched = False
        for line in readme.splitlines():
            if (
                name in line
                and f"{stats['span_hits']}/{questions}" in line
                and f"{stats['precise_hits']}/{questions}" in line
                and f"{stats['file_hits']}/{questions}" in line
            ):
                matched = True
        assert matched, name
    for repo_id, row in snapshot["by_repo"].items():
        count = row["questions"]
        bits = [
            repo_id,
            row["language"],
            f"{row['summary_span']}/{count}",
            f"{row['grep_span']}/{count}",
            f"{row['keyword_span']}/{count}",
            f"{row['hybrid_span']}/{count}",
        ]
        assert any(all(bit in line for bit in bits) for line in readme.splitlines()), repo_id


def test_old_accuracy_string_is_gone():
    banned = []
    for path in ROOT.rglob("*"):
        if ".git" in path.parts or path.suffix.lower() not in {".md", ".py", ".yml", ".yaml", ".json"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if _WITHDRAWN in text:
            banned.append(str(path.relative_to(ROOT)))
    assert banned == []
