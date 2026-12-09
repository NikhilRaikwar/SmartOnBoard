PYTHON ?= python3
ifneq ($(wildcard .venv/bin/python),)
PYTHON := .venv/bin/python
endif

.PHONY: setup run test eval docker health

.venv/bin/python:
	$(PYTHON) -m venv .venv
	.venv/bin/pip install -r requirements.txt

setup: .venv/bin/python
	@test -f .env || cp .env.example .env
	@echo "Edit .env to select a provider. LLM_PROVIDER=mock runs with no key."

run: .venv/bin/python
	.venv/bin/python app.py

test: .venv/bin/python
	.venv/bin/pytest -q

eval: .venv/bin/python
	.venv/bin/python evals/run_eval.py --mode keyless --check-snapshot

docker:
	docker compose up --build

health:
	curl -fsS http://127.0.0.1:5000/api/health
