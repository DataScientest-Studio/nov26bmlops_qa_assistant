import json

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from backend.api.assistant_api.observability.llm import (
    LLMMetricsHandler,
    configured_prices,
)
from backend.api.assistant_api.observability.metrics import Metrics

USAGE = {"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500}


def call(metrics, prices):
    model = GenericFakeChatModel(
        messages=iter([AIMessage(content="hello", usage_metadata=USAGE)]),
        callbacks=[LLMMetricsHandler(metrics, "fake", prices)],
    )
    model.invoke("hi")
    return metrics.summary()["llm"]


def test_tokens_latency_and_cost_are_recorded():
    llm = call(Metrics(), (2.0, 4.0))

    assert (llm["calls"], llm["errors"]) == (1, 0)
    assert (llm["input_tokens"], llm["output_tokens"]) == (1000, 500)
    assert llm["cost_usd"] == pytest.approx(0.004)
    assert llm["average_ms"] is not None


def test_cost_is_unknown_without_configured_prices():
    llm = call(Metrics(), None)

    assert llm["cost_usd"] is None
    assert llm["unpriced_calls"] == 1


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, None),
        ({"LLM_INPUT_COST_PER_MTOK": "1"}, None),
        ({"LLM_INPUT_COST_PER_MTOK": "<price>", "LLM_OUTPUT_COST_PER_MTOK": "2"}, None),
        ({"LLM_INPUT_COST_PER_MTOK": "-1", "LLM_OUTPUT_COST_PER_MTOK": "2"}, None),
        ({"LLM_INPUT_COST_PER_MTOK": "0.5", "LLM_OUTPUT_COST_PER_MTOK": "2"}, (0.5, 2.0)),
    ],
)
def test_prices_come_only_from_configuration(env, expected):
    assert configured_prices(env) == expected


def call_with_metadata(metrics, metadata):
    model = GenericFakeChatModel(
        messages=iter(
            [AIMessage(content="hello", usage_metadata=USAGE, response_metadata=metadata)]
        ),
        callbacks=[LLMMetricsHandler(metrics, "fake", None)],
    )
    model.invoke("hi")
    return metrics.summary()["llm"]


def test_proxy_fallback_is_counted():
    llm = call_with_metadata(
        Metrics(),
        {"model_name": "openai/gpt-oss-120b", "headers": {"X-LiteLLM-Attempted-Fallbacks": "1"}},
    )

    assert llm["fallbacks"] == 1


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"headers": {}},
        {"headers": {"x-litellm-attempted-fallbacks": "0"}},
        {"headers": {"x-litellm-attempted-fallbacks": "not-a-number"}},
    ],
)
def test_calls_without_fallback_are_not_counted(metadata):
    assert call_with_metadata(Metrics(), metadata)["fallbacks"] == 0


def test_failed_model_calls_are_counted():
    metrics = Metrics()

    def fail():
        raise RuntimeError("provider down")
        yield

    model = GenericFakeChatModel(
        messages=fail(), callbacks=[LLMMetricsHandler(metrics, "fake")]
    )
    with pytest.raises(RuntimeError):
        model.invoke("hi")

    assert metrics.summary()["llm"]["errors"] == 1


def test_existing_assistant_endpoints_report_model_usage(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("CHAT_MODEL", "groq:openai/gpt-oss-120b")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    from langchain_groq import ChatGroq

    from backend.api.assistant_api.main import app
    from backend.api.assistant_api.observability.metrics import metrics
    from backend.api.assistant_api.routes.common import get_current_user

    answer = {"is_optimal": True, "issues": "none", "improvements": "none"}

    def generate(self, messages, stop=None, run_manager=None, **kwargs):
        message = AIMessage(content=json.dumps(answer), usage_metadata=USAGE)
        return ChatResult(generations=[ChatGeneration(message=message)])

    monkeypatch.setattr(ChatGroq, "_generate", generate)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: "metrics_user"
    )
    before = metrics.summary()["llm"]

    response = TestClient(app).post(
        "/analyze", json={"code": "def f(): return 1", "session_id": "metrics_user"}
    )
    after = metrics.summary()["llm"]

    assert response.status_code == 200
    assert after["calls"] == before["calls"] + 1
    assert after["input_tokens"] == before["input_tokens"] + 1000
