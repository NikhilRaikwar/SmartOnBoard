# Deploy SmartOnboard

The app is a single Flask process. Traces and the code index live in SQLite on local disk. One Gunicorn worker is the supported process model. There is no user authentication on the HTTP API.

## One command

From a fresh clone, with Python 3.11, GNU make, and git:

```bash
make eval
```

That creates `.venv`, installs dependencies, clones the pinned repositories, and checks the keyless numbers against `evals/keyless_snapshot.json`.

To serve the UI:

```bash
make setup
make run
```

Open `http://127.0.0.1:5000` and `GET /api/health`.

## Container

```bash
cp .env.example .env
docker compose up --build
```

The image defaults to `LLM_PROVIDER=mock` and `AGENT_QA_ENABLED=false`, so it answers from the deterministic scan when no key is present. The entrypoint drops to a non-root user. A named volume holds `.smartonboard_cache`.

Health check: `GET /api/health`. The body reports the provider name and whether a key is configured. It does not return the key.

## Choose a model

Set one provider in `.env` and turn the agent on:

```env
LLM_PROVIDER=openai
OPENAI_API_KEY=...
OPENAI_MODEL=gpt-4o-mini
AGENT_QA_ENABLED=true
```

or:

```env
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=...
ANTHROPIC_MODEL=claude-sonnet-4-5
AGENT_QA_ENABLED=true
```

OpenRouter uses the same tool loop with `LLM_PROVIDER=openrouter`. Anthropic has no embeddings API, so chunk vectors use the local ONNX model `BAAI/bge-small-en-v1.5`. OpenAI and OpenRouter use `EMBEDDING_MODEL` and, if that call fails, the same local model. The hashing embedder runs only when the ONNX model cannot be loaded. The log line says when a fallback happens. The first index downloads the ONNX file into `FASTEMBED_CACHE_PATH` (by default `.smartonboard_cache/fastembed`).

Timeouts and retries: `LLM_TIMEOUT_SECONDS` (default 45) and `LLM_MAX_RETRIES` (default 2). Retries cover timeouts, 408, 409, 429, and 5xx. A 401 fails immediately. If the provider call still fails, `/api/chat` returns the deterministic summary with HTTP 200 and `mode: deterministic-fallback`.

Cost is stored only when you set `LLM_PRICE_IN_PER_MILLION` and `LLM_PRICE_OUT_PER_MILLION`, or when the model id ends in `:free` (recorded as 0). Otherwise `cost_usd` is null.

## What this is not

- Do not put the container on the public internet without an authenticating proxy. The API has no login.
- Do not run more than one worker against the SQLite trace file.
- Private GitHub repositories are out of scope. The analyzer clones public `https://github.com/<owner>/<repo>` URLs.
- A live agent accuracy number is not produced here. See `evals/README.md`.
