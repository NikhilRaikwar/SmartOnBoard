"""Provider swap, retries, cost, and secret handling."""

from __future__ import annotations

import math

import pytest

from app import app
from core.config import load_settings
from core.llm import (
    LLMUnavailable,
    MockProvider,
    anthropic_response_to_openai,
    chat,
    estimate_cost_usd,
    hashing_embed,
    openai_messages_to_anthropic,
    should_retry,
)


def test_reranker_is_kept_only_when_span_hits_rise():
    from core.local_embed import keep_reranker

    assert keep_reranker(19, 22) is True
    assert keep_reranker(19, 19) is False
    assert keep_reranker(19, 9) is False


def test_hashing_remains_the_fallback_when_the_local_model_is_missing(monkeypatch):
    import core.local_embed as local_embed

    def explode(texts):
        raise local_embed.LocalEmbedError("missing")

    monkeypatch.setattr(local_embed, "passage_embed", explode)
    vectors = local_embed.embed_or_hash(["alpha"])
    assert len(vectors) == 1
    assert len(vectors[0]) == local_embed.HASH_FALLBACK_DIM


def test_hashing_embed_is_deterministic():
    first = hashing_embed(["alpha"], dim=32)
    second = hashing_embed(["alpha"], dim=32)
    other = hashing_embed(["beta"], dim=32)
    assert first == second
    assert first != other
    norm = math.sqrt(sum(value * value for value in first[0]))
    assert abs(norm - 1.0) < 1e-6


def test_placeholder_key_is_not_configured(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "your_openai_api_key_here")
    settings = load_settings()
    assert settings.provider_configured is False
    assert "your_openai_api_key_here" not in repr(settings)


def test_settings_repr_hides_a_real_key(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-super-secret-key")
    assert "sk-super-secret-key" not in repr(load_settings())
    assert load_settings().provider_configured is True


def test_missing_provider_key_raises(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(LLMUnavailable):
        from core.llm import get_client

        get_client()


def test_auth_errors_are_not_retried():
    class FakeClient:
        def __init__(self):
            self.calls = 0
            self.chat = self
            self.completions = self

        def create(self, **kwargs):
            self.calls += 1
            error = Exception("denied")
            error.status_code = 401
            raise error

    fake = FakeClient()
    with pytest.raises(LLMUnavailable):
        chat([{"role": "user", "content": "hi"}], client=fake)
    assert fake.calls == 1
    assert should_retry(type("E", (Exception,), {"status_code": 401})(), 0, 2) is False
    assert should_retry(type("E", (Exception,), {"status_code": 429})(), 0, 2) is True


def test_transient_error_is_retried(monkeypatch):
    sleeps = []
    monkeypatch.setattr("core.llm.time.sleep", lambda seconds: sleeps.append(seconds))

    class FakeClient:
        def __init__(self):
            self.calls = 0
            self.chat = self
            self.completions = self

        def create(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                error = Exception("busy")
                error.status_code = 429
                raise error

            class Message:
                content = "ok"
                tool_calls = None

            class Choice:
                message = Message()

            class Usage:
                prompt_tokens = 2
                completion_tokens = 3

            class Response:
                choices = [Choice()]
                usage = Usage()

            return Response()

    fake = FakeClient()
    result = chat([{"role": "user", "content": "hi"}], client=fake)
    assert fake.calls == 2
    assert sleeps
    assert result["content"] == "ok"
    assert result["usage"]["in"] == 2


def test_cost_is_unknown_without_a_price(monkeypatch):
    monkeypatch.delenv("LLM_PRICE_IN_PER_MILLION", raising=False)
    monkeypatch.delenv("LLM_PRICE_OUT_PER_MILLION", raising=False)
    assert estimate_cost_usd("gpt-4o-mini", 1000, 1000) is None
    assert estimate_cost_usd("mock-deterministic", 10, 10) == 0.0
    assert estimate_cost_usd("meta-llama/llama-3.3-70b-instruct:free", 10, 10) == 0.0


def test_cost_uses_configured_prices(monkeypatch):
    monkeypatch.setenv("LLM_PRICE_IN_PER_MILLION", "2")
    monkeypatch.setenv("LLM_PRICE_OUT_PER_MILLION", "8")
    assert estimate_cost_usd("gpt-4o-mini", 1_000_000, 1_000_000) == pytest.approx(10.0)


def test_anthropic_tool_loop_translation():
    system, messages = openai_messages_to_anthropic(
        [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "question"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tool_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "tool_1", "name": "read_file", "content": "print(1)"},
        ]
    )
    assert system == "sys"
    assert messages[1]["content"][0]["type"] == "tool_use"
    assert messages[1]["content"][0]["name"] == "read_file"
    assert messages[2]["content"][0]["type"] == "tool_result"
    translated = anthropic_response_to_openai(
        {
            "content": [{"type": "tool_use", "id": "tool_1", "name": "read_file", "input": {"path": "a.py"}}],
            "usage": {"input_tokens": 3, "output_tokens": 4},
        }
    )
    assert translated["tool_calls"][0]["function"]["name"] == "read_file"
    assert translated["usage"] == {"in": 3, "out": 4}


def test_homepage_does_not_claim_sqlite_vec():
    html = app.test_client().get("/").get_data(as_text=True)
    assert "sqlite-vec" not in html
    assert "SQLite + RRF" in html


def test_health_does_not_echo_secrets(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-secret-value")
    response = app.test_client().get("/api/health")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "sk-test-secret-value" not in body
    assert "configured" in body


def test_mock_provider_still_constructs():
    assert MockProvider().chat([{"role": "user", "content": "ping"}])["content"]
