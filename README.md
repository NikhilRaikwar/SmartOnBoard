# SmartOnboard

New engineers lose days finding where a framework actually implements the thing they need. SmartOnboard clones a public GitHub repository, records the facts a scanner can prove, and answers questions with file and line citations.

It is a read-only onboarding assistant: a deterministic scan, AST-aware chunks, hybrid retrieval, and a tool-using agent. The agent is optional. With no API key the app still produces the scan and the guide.

## Results

Protocol `span-contains-v1`. 56 questions, 8 repositories, 8 languages, each repository pinned to one commit. A hit means the cited line range overlaps the gold span and the pinned file text at those lines contains the answer. Precise means that range is at most 80 lines. File means the path matched and no line check was required.

These numbers are the keyless run committed in `evals/keyless_snapshot.json`. CI reclones the pins and fails if the counts change. No chat API was called. Dense vectors come from the local ONNX model `BAAI/bge-small-en-v1.5` (384 dimensions). It needs no API key. The hashing embedder is used only if that model fails to load, and this run did not use it.

| System | Span contains | Precise (≤80 lines) | File |
| --- | --- | --- | --- |
| deterministic_summary | 0/56 | 0/56 | 0/56 |
| grep | 19/56 | 19/56 | 36/56 |
| keyword_rag | 19/56 | 14/56 | 25/56 |
| hybrid_rag_keyless | 38/56 | 33/56 | 48/56 |
| hybrid_rag_rerank | 41/56 | 36/56 | 46/56 |

| Repo | Language | Questions | Summary | Grep | Keyword | Hybrid |
| --- | --- | --- | --- | --- | --- | --- |
| anyhow | Rust | 7 | 0/7 | 3/7 | 1/7 | 4/7 |
| cjson | C | 7 | 0/7 | 1/7 | 1/7 | 7/7 |
| express | JavaScript | 7 | 0/7 | 2/7 | 3/7 | 5/7 |
| flask | Python | 7 | 0/7 | 2/7 | 6/7 | 7/7 |
| gin | Go | 7 | 0/7 | 2/7 | 2/7 | 5/7 |
| gson | Java | 7 | 0/7 | 4/7 | 3/7 | 3/7 |
| is | TypeScript | 7 | 0/7 | 1/7 | 2/7 | 3/7 |
| sinatra | Ruby | 7 | 0/7 | 4/7 | 1/7 | 4/7 |

The LLM agent is **not measured**. A live number needs `python evals/run_eval.py --mode live` with a usable `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `OPENROUTER_API_KEY`. Replay then rescores the saved traces against the pinned files. This repository has no such recording.

An earlier README reported a live citation accuracy. That figure is withdrawn. The old harness copied answer paths into the system prompt, ran tools on this repository instead of the target, and counted any overlapping path as a hit. The table above replaces it.

`grep` and `keyword_rag` both land 19/56 span hits. `hybrid_rag_keyless` lands 38/56. Fusing `BAAI/bge-small-en-v1.5` with token overlap beats either lexical system on this set. A cross-encoder, `jinaai/jina-reranker-v1-tiny-en`, reranks the top 24 fused chunks down to 8 and lands 41/56 span hits, so it is kept. File hits move from 48/56 to 46/56 under that reranker. The earlier hashing embedder, width 64, scored 9/56 and is no longer the measured hybrid system.

## Quickstart

```bash
make eval
```

`make eval` creates a virtualenv, installs dependencies, clones the pinned repos, and checks the table above. It needs Python 3.11, make, git, and access to GitHub. It does not need an API key.

```bash
make setup
make run
```

Open `http://127.0.0.1:5000`. `GET /api/health` reports the provider and whether a key is set.

```bash
docker compose up --build
```

The image defaults to `LLM_PROVIDER=mock`. See [DEPLOY.md](DEPLOY.md) for OpenAI and Anthropic, timeouts, and the one-worker SQLite limit.

## Architecture

```mermaid
flowchart LR
  URL[Repo URL] --> Clone[Pinned or shallow clone]
  Clone --> Facts[Deterministic scan]
  Clone --> Chunk[Python AST chunks or 40-line windows]
  Chunk --> Store[SQLite chunks and vectors]
  Store --> Fuse[Token overlap plus cosine, RRF k=60]
  Facts --> Guide[Role-specific guide]
  Fuse --> Agent[Read-only ReAct loop, 8 steps]
  Agent --> Answer["Answer with path:start-end"]
  Agent --> Trace[Steps, latency, tokens, cost]
```

| Piece | Where | Role |
| --- | --- | --- |
| Scan | `core/analyzer_real.py` | Languages, manifests, entry points, setup commands |
| Chunks | `core/chunk.py` | Python classes and functions; other languages use windows |
| Index | `core/rag.py` | JSON vectors in SQLite, token overlap, RRF |
| Agent | `core/agent.py` | `list_files`, `read_file`, `search_code`, `vector_search`, `get_setup_info` |
| Providers | `core/llm.py` | OpenAI, Anthropic, OpenRouter, AIML, or mock |
| Traces | `core/runs.py` | Latency, step trace, tokens, cost when a price is set |
| Eval | `evals/run_eval.py` | Pinned checkouts and span scoring |

`sqlite-vec` is not loaded. Cosine similarity runs in Python over the stored vectors.

## Design decisions

- **Facts and prose stay apart.** The scanner fills languages, manifests, and commands. The model is not asked to invent those. The eval prompt sent to an agent is only the repository URL and the language. Gold paths are not in it.
- **Citations are line ranges.** The scored object is `path:start-end` in the final answer. Opening a file is recorded in the trace and does not award a hit.
- **Retrieval has a lexical baseline.** Grep and keyword search run with no neural model. Hybrid retrieval adds `BAAI/bge-small-en-v1.5` through ONNX and fuses it with token overlap by RRF (`k = 60`). The hashing embedder remains only as a fallback when that file cannot be loaded.
- **Providers share one tool loop.** OpenAI and OpenRouter use Chat Completions. Anthropic Messages are translated at the boundary in `core/llm.py`. Timeouts default to 45 seconds. Retries cover 429 and 5xx, not 401. A failed call falls back to the deterministic summary and returns HTTP 200.
- **Cost stays null when the price is unknown.** Mock and model ids ending in `:free` are stored as 0. Any other model needs `LLM_PRICE_IN_PER_MILLION` and `LLM_PRICE_OUT_PER_MILLION`. The trace does not invent a dollar amount.
- **The index and the trace file are SQLite.** The container runs one Gunicorn worker for that reason.

## Failure modes

- Hybrid span hits are 38/56 and precise hits are 33/56. Five hits are wider than 80 lines, which is what a whole Python class chunk looks like.
- The reranker improves span hits from 38/56 to 41/56 and precise hits from 33/56 to 36/56. It also drops file hits from 48/56 to 46/56. It is kept because the span metric rose.
- Questions were written while reading the pinned files. Several name the symbol (`res.json`, `cJSON_Parse`). That favors grep. The set is frozen in git; it is not a hidden holdout.
- The agent earns nothing for a file it read but did not cite with lines.
- The HTTP API has no authentication. Do not expose it without a proxy that adds access control.
- Private repositories, clone timeouts, and a missing `git` binary stop analysis. The UI should show the error from `/api/analyze` rather than a partial guide.
- Anthropic has no embeddings endpoint, and a missing OpenAI or OpenRouter embeddings call takes the same path: the local ONNX model, then the hashing embedder if the ONNX file cannot be loaded. The log line names which one ran.
- A live agent score is not in this README. Treating the withdrawn figure as current would repeat the original mistake.

## What I'd do next

- Record one live agent run with a pinned model id, commit the traces, and add a replay row to the table. Until that exists, the agent stays "not measured".
- Chunk methods inside large classes so a hit on `Flask.wsgi_app` is not the whole class. The 38/56 versus 33/56 gap is the reason.
- Add a second question split that does not contain the symbol name, and report it separately.
- Load `sqlite-vec` behind the same search API only after a test shows the extension loaded. The README should keep saying Python cosine until then.

## Reproduce

```bash
make eval
```

Details, the gold-span rules, and the live-recording format are in [evals/README.md](evals/README.md).

## License

MIT. See [LICENSE](LICENSE).
