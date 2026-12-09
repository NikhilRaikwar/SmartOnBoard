# Evaluation

This harness measures whether a system cites a file and a line range that contain the answer. It does not measure whether a path string overlapped a list of acceptable files.

## What is measured

Each question has one or more gold spans: a path, a line range, and the exact text that must appear there. The text was copied from a pinned commit. Before scoring, the harness opens that commit and checks the text is still on those lines. A mismatch fails the run. That is a dataset bug, not a model miss.

A prediction is a span hit when all of the following are true:

1. The path matches a gold path.
2. The cited line range overlaps the gold range.
3. Every `must_contain` string is present in the cited lines of the pinned file.

A precise hit is a span hit whose cited range is at most 80 lines. A path with no line numbers counts as a file hit only. Files a tool opened but the answer did not cite do not count. That split is what `cited_spans` means in `core/agent.py`. The older `citations` list is an audit trail.

The agent context for every question is the repository URL and the language. It does not include gold paths, gold text, entry points, or key files. `tests/test_honest_eval.py` locks that.

## Systems in the keyless snapshot

| Id | What it does | Model call |
| --- | --- | --- |
| `deterministic_summary` | The existing summary helper, given the same empty structural context | no |
| `grep` | Top 5 lines. Tokens of length at least 3, dotted names kept, function words dropped. Case-sensitive matches and definition-shaped lines rank higher | no |
| `keyword_rag` | Top 8 chunks from token-overlap search in the product index | no |
| `hybrid_rag_keyless` | Top 8 chunks. Token overlap fused with cosine search over `BAAI/bge-small-en-v1.5` (ONNX, 384 dimensions, no API key) | no chat API |
| `hybrid_rag_rerank` | The top 24 fused chunks, reordered by `jinaai/jina-reranker-v1-tiny-en`, then cut to 8. Present only because span hits beat the hybrid row | no chat API |

Reciprocal rank fusion uses the product constant `k = 60`. Python files are chunked at classes and functions. Other languages use a 40-line window with a 10-line overlap. A class-sized chunk can contain the answer and still fail the precise column.

The LLM agent is not in the snapshot. Keyless mode does not call a chat provider. `--mode live` runs the read-only agent against the same checkouts and the same ONNX index, writes `evals/recordings/<id>.json`, and does not change the snapshot. `--mode replay` throws away any pass bit inside a recording and scores the cited lines against the pinned files. With no recordings, replay prints that the agent was not measured and exits 0.

There is no accuracy gate. CI fails when a fresh keyless run disagrees with `evals/keyless_snapshot.json`, or when a gold span is not in the pinned file.

## How to reproduce

```bash
make eval
```

That is `python evals/run_eval.py --mode keyless --check-snapshot` after installing dependencies. It needs git, Python 3.11, and network access to GitHub. Checkouts are cached under `.smartonboard_cache/eval_repos/`.

A maintainer who changes the dataset or the scorer regenerates the snapshot with `--write-snapshot` and commits the new file. Do not edit the hit counts by hand.

## Limits

- The measured dense channel is `BAAI/bge-small-en-v1.5`, not a hosted embedding API. The hashing embedder is the fallback when that ONNX model cannot be loaded. This snapshot did not use the fallback. A provider embedding is a different system and is not claimed here.
- The reranker stays in the table because its span hits (41/56) beat hybrid retrieval (38/56). File hits fell from 48/56 to 46/56. A future reranker that does not raise span hits is dropped by `keep_reranker`.
- Questions were written while reading the pinned files. The baselines do not see the gold spans, but the set is author-selected and frozen. It is not a hidden test set.
- Many questions name the symbol an engineer would type (`res.json`, `cJSON_Parse`). That favors the grep baseline. It is still a localization task, not an open design review.
- Python AST chunks can be an entire class, so a retrieval hit can be hundreds of lines.
- Eight repositories and the question count in the snapshot are not a substitute for a human preference eval.
- No live model has been scored in this tree. Publishing a model accuracy requires a recording produced by `--mode live` with a real key, then replay. Do not fill that gap with a guessed percentage.
- The previous live citation figure is withdrawn. The old harness copied answer paths into the system prompt, pointed the tools at this repository, and treated any overlapping path as a hit.

## Live run

Set a usable key and a price if you want cost filled in. Then:

```bash
LLM_PROVIDER=openai OPENAI_API_KEY=... python evals/run_eval.py --mode live --require-live
python evals/run_eval.py --mode replay
```

GitHub Actions runs the keyless check on every push. The live job runs only when the repository variable `RUN_LIVE_EVAL` is `true`. It fails if the key is missing, so an empty secret cannot look like a pass.
