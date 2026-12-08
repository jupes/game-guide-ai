"""Exercise the pinned SDK with synthetic HTTP exchanges for the baseline and candidate profiles.

These tests establish local serialization and normalization. Acceptance by each
vendor, including its output cap and optional usage fields, needs a live run.
"""

import json
from unittest.mock import Mock

import httpx
import openai
import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from langsmith import tracing_context

import config
from service.generate import AttemptObserver, GenerationResult, GenerationUsage, generate_result
from service.model_catalog import CATALOG, DEFAULT_ALIAS
from service.providers import ProviderClientFactory


def invoke(monkeypatch, alias, response, requests, observer, *, status=200):
    profile = CATALOG[alias]
    # All SDK requests terminate here, including a request that picks the wrong URL.
    def respond(request):
        requests.append(request)
        return httpx.Response(status, json=response, headers={"x-request-id": "fixture-http-id"})

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: transport.handle_request(request))
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openai.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-baseline")
    monkeypatch.setattr(config, "LLM_MAX_OUTPUT_TOKENS", 432)
    monkeypatch.setattr(config, "TEMPERATURE", 0.4)
    factory = ProviderClientFactory()
    if alias == DEFAULT_ALIAS:
        client = factory.client_for(alias)
    else:
        assert not profile.enabled
        monkeypatch.setenv(profile.secret_env, "fixture-provider")
        client = factory._build(profile)
    with client.root_client, tracing_context(enabled=False):
        return generate_result(
            [SystemMessage("Fixture instruction."), HumanMessage("Fixture question?")],
            alias=alias, client=client, observer=observer, max_attempts=2, sleep=lambda _: None,
        )


@pytest.mark.parametrize(("alias", "url", "details", "cached", "reasoning"), [
    ("gpt-4o-mini", "https://openai.invalid/v1/chat/completions",
     {"prompt_tokens_details": {"cached_tokens": 2}, "completion_tokens_details": {"reasoning_tokens": 0}}, 2, 0),
    ("deepseek-v4-flash", "https://api.deepseek.com/chat/completions",
     {"prompt_cache_hit_tokens": 3, "prompt_cache_miss_tokens": 22, "prompt_tokens_details": {"cached_tokens": 3},
      "completion_tokens_details": {"reasoning_tokens": 2}}, 3, 2),
    ("qwen-flash-us", "https://dashscope-us.aliyuncs.com/compatible-mode/v1/chat/completions",
     {"prompt_tokens_details": {"cached_tokens": 4}, "completion_tokens_details": {"reasoning_tokens": 0}}, 4, 0),
    ("kimi-k3", "https://api.moonshot.ai/v1/chat/completions", {}, None, None),
])
def test_completion_wire_contract(monkeypatch, alias, url, details, cached, reasoning):
    response = {
        "id": "chatcmpl-fixture", "object": "chat.completion", "created": 1000, "model": alias,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "  Fixture reply.  "},
                     "finish_reason": "length"}],
        "usage": {"prompt_tokens": 25, "completion_tokens": 7, "total_tokens": 32, **details},
    }
    requests = []
    observer = Mock(spec=AttemptObserver)
    result = invoke(monkeypatch, alias, response, requests, observer)
    request, = requests
    assert request.method == "POST" and str(request.url) == url
    expected_key = "fixture-baseline" if alias == DEFAULT_ALIAS else "fixture-provider"
    assert request.headers["authorization"] == f"Bearer {expected_key}"
    assert json.loads(request.content) == {
        "model": alias, "max_completion_tokens": 432, "temperature": 0.4, "stream": False,
        "messages": [
            {"role": "system", "content": "Fixture instruction."},
            {"role": "user", "content": "Fixture question?"},
        ],
    }
    assert result == GenerationResult(
        text="Fixture reply.", usage=GenerationUsage(25, cached, 7, reasoning),
        provider_request_id="chatcmpl-fixture", finish_reason="length",
    )
    observer.record.assert_called_once_with(alias=alias, result=result, error=None)


def test_absent_completion_id_and_usage_remain_unknown(monkeypatch):
    response = {
        "object": "chat.completion", "created": 1000, "model": "kimi-k3",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Fixture."}, "finish_reason": "stop"}],
    }
    result = invoke(monkeypatch, "kimi-k3", response, [], Mock(spec=AttemptObserver))
    assert result.provider_request_id is None
    assert result.usage == GenerationUsage()


@pytest.mark.parametrize(("alias", "status", "error", "attempts"), [
    ("deepseek-v4-flash", 400, openai.BadRequestError, 1),
    ("qwen-flash-us", 401, openai.AuthenticationError, 1),
    ("kimi-k3", 429, openai.RateLimitError, 2),
])
def test_http_errors_are_observed_once_per_actual_request(monkeypatch, alias, status, error, attempts):
    requests = []
    observer = Mock(spec=AttemptObserver)
    with pytest.raises(error) as raised:
        invoke(monkeypatch, alias, {"error": {"message": "Fixture rejection."}}, requests, observer, status=status)
    assert len(requests) == observer.record.call_count == attempts
    for call in observer.record.call_args_list:
        assert call.kwargs["alias"] == alias and call.kwargs["result"] is None
        assert isinstance(call.kwargs["error"], error) and call.kwargs["error"].status_code == status
    assert observer.record.call_args.kwargs["error"] is raised.value
