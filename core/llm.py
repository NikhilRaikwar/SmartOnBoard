"""
LLM and embedding gateway.

Providers:
- openai: OpenAI Chat Completions
- anthropic: Anthropic Messages API, translated to the same tool-call shape
- openrouter: OpenAI-compatible router (can front either vendor)
- aiml: OpenAI-compatible fallback
- mock: deterministic offline client

Embeddings use the provider when that provider has an embeddings endpoint and a
usable key. Otherwise the local ONNX model is used. The hashing embedder runs
only if that model cannot be loaded.
Cost is 0 for the mock client and for model ids that end in ``:free``.
Every other model stays ``None`` until ``LLM_PRICE_IN_PER_MILLION`` and
``LLM_PRICE_OUT_PER_MILLION`` are set. An unknown price is not reported as zero.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from typing import Any, Callable, Dict, List, Optional, Union

from core.config import load_settings


class LLMUnavailable(Exception):
    """Raised when a provider is unconfigured or a call fails."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}
_EMBED_FALLBACK_LOGGED = False


def hashing_embed(texts: List[str], dim: int = 64) -> List[List[float]]:
    """Deterministic unit vectors. They are not a semantic embedding model."""
    width = max(8, int(dim))
    vectors: List[List[float]] = []
    for text in texts:
        digest = hashlib.sha256(text.encode("utf-8", errors="ignore")).digest()
        raw: List[float] = []
        for index in range(width):
            mixed = (digest[index % len(digest)] ^ ((index * 37) & 0xFF)) - 128
            raw.append(mixed / 128.0)
        norm = math.sqrt(sum(value * value for value in raw)) or 1.0
        vectors.append([value / norm for value in raw])
    return vectors


class MockProvider:
    """Deterministic keyless client for tests and offline development."""

    def __init__(self, script: Optional[List[Dict[str, Any]]] = None):
        self.script = list(script) if script else []
        self.script_index = 0

    def chat(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: int = 800,
        temperature: float = 0.2,
        tools: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        if self.script:
            step = self.script[min(self.script_index, len(self.script) - 1)]
            self.script_index += 1
            if "tool_calls" in step:
                formatted_calls = []
                for idx, tool_call in enumerate(step["tool_calls"]):
                    call_id = tool_call.get("id") or f"call_mock_{idx}_{self.script_index}"
                    formatted_calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": tool_call.get("name", ""),
                                "arguments": json.dumps(tool_call.get("args") or tool_call.get("arguments") or {}),
                            },
                        }
                    )
                return {"content": None, "tool_calls": formatted_calls, "usage": {"in": 0, "out": 0}}
            final_text = step.get("final") or step.get("content") or "Mock answer."
            return {"content": final_text, "tool_calls": [], "usage": {"in": 0, "out": 0}}

        last_msg = messages[-1]["content"] if messages else ""
        return {
            "content": f"Mock analysis answer for query: '{last_msg}'. See `README.md` and detected manifests.",
            "tool_calls": [],
            "usage": {"in": 0, "out": 0},
        }

    def embed(self, texts: List[str], **kwargs: Any) -> List[List[float]]:
        dim = int(kwargs.get("dim") or 1536)
        return hashing_embed(texts, dim=dim)


class AnthropicProvider:
    """Anthropic Messages client that speaks the agent's OpenAI-shaped loop."""

    def __init__(
        self,
        api_key: str,
        model: str,
        timeout_s: float,
        post: Optional[Callable[..., Dict[str, Any]]] = None,
    ):
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s
        self._post = post or _post_anthropic

    def chat(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: int = 800,
        temperature: float = 0.2,
        tools: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        system, converted = openai_messages_to_anthropic(messages)
        body: Dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": converted or [{"role": "user", "content": ""}],
        }
        if system:
            body["system"] = system
        anthropic_tools = openai_tools_to_anthropic(tools)
        if anthropic_tools:
            body["tools"] = anthropic_tools
        payload = self._post(
            "https://api.anthropic.com/v1/messages",
            {
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            body,
            self.timeout_s,
        )
        return anthropic_response_to_openai(payload)


def openai_messages_to_anthropic(messages: List[Dict[str, Any]]) -> tuple:
    """Translate the agent transcript into an Anthropic system string and messages."""
    system_parts: List[str] = []
    converted: List[Dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            if message.get("content"):
                system_parts.append(str(message["content"]))
            continue
        if role == "assistant":
            blocks: List[Dict[str, Any]] = []
            if message.get("content"):
                blocks.append({"type": "text", "text": message["content"]})
            for tool_call in message.get("tool_calls") or []:
                function = tool_call.get("function") or {}
                raw_args = function.get("arguments") or "{}"
                if isinstance(raw_args, str):
                    try:
                        parsed = json.loads(raw_args)
                    except json.JSONDecodeError:
                        parsed = {"_raw": raw_args}
                else:
                    parsed = raw_args
                if not isinstance(parsed, dict):
                    parsed = {"value": parsed}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tool_call.get("id") or "tool",
                        "name": function.get("name") or "",
                        "input": parsed,
                    }
                )
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            converted.append({"role": "assistant", "content": blocks})
            continue
        if role == "tool":
            converted.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": message.get("tool_call_id") or "",
                            "content": message.get("content") or "",
                        }
                    ],
                }
            )
            continue
        converted.append({"role": "user", "content": message.get("content") or ""})
    return "\n\n".join(system_parts), converted


def openai_tools_to_anthropic(tools: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    converted = []
    for tool in tools or []:
        function = tool.get("function") or {}
        converted.append(
            {
                "name": function.get("name") or "",
                "description": function.get("description") or "",
                "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return converted


def anthropic_response_to_openai(payload: Dict[str, Any]) -> Dict[str, Any]:
    text: List[str] = []
    tool_calls = []
    for block in payload.get("content") or []:
        if block.get("type") == "text":
            text.append(block.get("text") or "")
        elif block.get("type") == "tool_use":
            tool_calls.append(
                {
                    "id": block.get("id"),
                    "type": "function",
                    "function": {
                        "name": block.get("name") or "",
                        "arguments": json.dumps(block.get("input") or {}),
                    },
                }
            )
    usage = payload.get("usage") or {}
    content = "\n".join(part for part in text if part) or None
    return {
        "content": content,
        "tool_calls": tool_calls,
        "usage": {
            "in": int(usage.get("input_tokens") or 0),
            "out": int(usage.get("output_tokens") or 0),
        },
    }


def _post_anthropic(url: str, headers: Dict[str, str], body: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
    import requests

    response = requests.post(url, headers=headers, json=body, timeout=timeout_s)
    if response.status_code >= 400:
        detail = (response.text or "")[:240]
        raise LLMUnavailable(f"Anthropic HTTP {response.status_code}: {detail}", status_code=response.status_code)
    return response.json()


def should_retry(exc: BaseException, attempt: int, max_retries: int) -> bool:
    """Retry timeouts and transient HTTP statuses. Do not retry auth or bad requests."""
    if attempt >= max_retries:
        return False
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    if status in RETRYABLE_STATUS:
        return True
    if status is not None:
        return False
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return "timeout" in name or "timeout" in text or "connection" in name


def get_client() -> Union[MockProvider, AnthropicProvider, Any]:
    """Return the configured client or raise LLMUnavailable."""
    settings = load_settings()
    provider = settings.llm_provider

    if provider == "mock":
        return MockProvider()

    if provider == "anthropic":
        if not settings.anthropic_api_key:
            raise LLMUnavailable("ANTHROPIC_API_KEY is not set.")
        return AnthropicProvider(
            api_key=settings.anthropic_api_key,
            model=settings.anthropic_model,
            timeout_s=settings.request_timeout_s,
        )

    if provider == "openai":
        if not settings.openai_api_key:
            raise LLMUnavailable("OPENAI_API_KEY is not set.")
        from openai import OpenAI

        return OpenAI(api_key=settings.openai_api_key, timeout=settings.request_timeout_s, max_retries=0)

    if provider == "openrouter":
        if not settings.openrouter_api_key:
            raise LLMUnavailable("OPENROUTER_API_KEY is not set.")
        from openai import OpenAI

        return OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=settings.openrouter_api_key,
            timeout=settings.request_timeout_s,
            max_retries=0,
            default_headers={
                "HTTP-Referer": "https://smartonboard.dev",
                "X-Title": "SmartOnboard",
            },
        )

    if provider == "aiml":
        if not settings.aiml_api_key:
            raise LLMUnavailable("AIML_API_KEY is not set.")
        from openai import OpenAI

        return OpenAI(
            base_url="https://api.aimlapi.com/v1",
            api_key=settings.aiml_api_key,
            timeout=settings.request_timeout_s,
            max_retries=0,
        )

    raise LLMUnavailable(f"Unsupported LLM provider: {provider}")


def chat(
    messages: List[Dict[str, Any]],
    max_tokens: int = 800,
    temperature: float = 0.2,
    tools: Optional[List[Dict[str, Any]]] = None,
    client: Optional[Union[Any, MockProvider, AnthropicProvider]] = None,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Chat completion. Retries transient failures with exponential backoff."""
    if client is None:
        client = get_client()

    if isinstance(client, (MockProvider, AnthropicProvider)):
        call = lambda: client.chat(
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            tools=tools,
        )
        if isinstance(client, MockProvider):
            return call()
        return _with_retries(call)

    settings = load_settings()
    chosen_model = model or settings.model
    kwargs: Dict[str, Any] = {
        "model": chosen_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"

    def _openai_call() -> Dict[str, Any]:
        response = client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        message = choice.message
        tool_calls = []
        if getattr(message, "tool_calls", None):
            for tool_call in message.tool_calls:
                tool_calls.append(
                    {
                        "id": tool_call.id,
                        "type": "function",
                        "function": {
                            "name": tool_call.function.name,
                            "arguments": tool_call.function.arguments,
                        },
                    }
                )
        usage = {"in": 0, "out": 0}
        if getattr(response, "usage", None):
            usage["in"] = getattr(response.usage, "prompt_tokens", 0) or 0
            usage["out"] = getattr(response.usage, "completion_tokens", 0) or 0
        return {"content": message.content, "tool_calls": tool_calls, "usage": usage}

    return _with_retries(_openai_call)


def _with_retries(call: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    settings = load_settings()
    max_retries = settings.max_retries
    last_exc: Optional[BaseException] = None
    for attempt in range(max_retries + 1):
        try:
            return call()
        except Exception as exc:
            last_exc = exc
            if should_retry(exc, attempt, max_retries):
                time.sleep(min(8, 2 ** attempt))
                continue
            status = getattr(exc, "status_code", None)
            raise LLMUnavailable(f"LLM chat call failed: {exc}", status_code=status) from exc
    raise LLMUnavailable(f"LLM chat call failed after retries: {last_exc}")


def embed(
    texts: List[str],
    client: Optional[Union[Any, MockProvider]] = None,
    model: Optional[str] = None,
    batch_size: int = 64,
) -> List[List[float]]:
    """Embed texts. Falls back to the hashing embedder and logs that once."""
    global _EMBED_FALLBACK_LOGGED
    if not texts:
        return []

    settings = load_settings()
    if client is None:
        try:
            client = get_client()
        except LLMUnavailable:
            client = MockProvider()

    use_provider = (
        settings.embedding_mode == "provider"
        and client is not None
        and not isinstance(client, (MockProvider, AnthropicProvider))
    )
    if not use_provider:
        return _embed_without_provider(texts)

    embed_model = model or settings.embedding_model
    all_vectors: List[List[float]] = []
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        try:
            response = client.embeddings.create(input=batch, model=embed_model)
            for item in response.data:
                all_vectors.append(item.embedding)
        except Exception as exc:
            if not _EMBED_FALLBACK_LOGGED:
                _EMBED_FALLBACK_LOGGED = True
                logging.getLogger("smartonboard").warning(
                    "embedding request failed (%s); using the local ONNX model or the hashing fallback",
                    type(exc).__name__,
                )
            all_vectors.extend(_embed_without_provider(batch))
    return all_vectors


def _embed_without_provider(texts: List[str]) -> List[List[float]]:
    """Local ONNX embeddings, then the hashing embedder if the model is missing."""
    from core.local_embed import embed_or_hash

    return embed_or_hash(texts)


def active_model_name(client: Optional[Any] = None) -> str:
    if isinstance(client, MockProvider):
        return "mock-deterministic"
    if isinstance(client, AnthropicProvider):
        return client.model
    return load_settings().model


def estimate_cost_usd(model: str, tokens_in: int, tokens_out: int) -> Optional[float]:
    """Return USD cost, 0 for mock and ``:free`` models, or None if the price is unset."""
    if model == "mock-deterministic" or (model or "").endswith(":free"):
        return 0.0
    settings = load_settings()
    if settings.price_in_per_million is None or settings.price_out_per_million is None:
        return None
    return (tokens_in * settings.price_in_per_million + tokens_out * settings.price_out_per_million) / 1_000_000.0


def llm_status() -> Dict[str, Any]:
    """Public provider status. Never includes secret values."""
    settings = load_settings()
    status = settings.public_dict()
    return {
        "provider": settings.llm_provider,
        "configured": settings.provider_configured,
        "available": settings.provider_configured,
        "model": settings.model,
        "timeout_s": settings.request_timeout_s,
        "max_retries": settings.max_retries,
        "embedding": settings.embedding_mode,
        "local_embedding_model": "BAAI/bge-small-en-v1.5",
        "price_configured": status["price_configured"],
    }
