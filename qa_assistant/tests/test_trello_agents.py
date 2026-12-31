import json

import httpx
import pytest
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models.base import OpenAIInvalidRequestError
from langchain.agents.structured_output import StructuredOutputValidationError

from backend.api.assistant_api.agents.trello_agents import (
    LLMManualTestCaseWriter,
    LLMTicketTestWriter,
    TestGenerationFormatError as GenerationFormatError,
)
from backend.api.assistant_api.store.documents import HeldOutDocument
from backend.api.assistant_api.workflow.trello_test_generation import REQUEST_PAYLOAD_BYTES


def model(reply, seen):
    def handle(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "t", "object": "chat.completion", "created": 1, "model": "fake",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(reply)}}]})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    return ChatOpenAI(model="fake", base_url="http://local.invalid/v1", api_key="test", http_client=client)


CASES = {"cases": [{"title": "t", "level": "e2e", "criterion_id": "AC-1-1", "criterion": "x",
                    "preconditions": [], "steps": ["s"], "expected": "e", "basis": "x"}],
         "questions": []}
TESTS = {"imports": ["import pytest"],
         "tests": [{"criterion_id": "AC-1-1", "code": "def test_a():\n    pass\n",
                    "case_id": "TC-01", "extra_reason": ""}],
         "left_out": []}
BROKEN = {**CASES, "cases": [{**CASES["cases"][0], "level": "manual"}]}
DATA = {"card": {"title": "TX-1", "description": "AC-1-1: x"}, "pull_request": {"files": []}}


@pytest.mark.parametrize("agent,reply,marker", [
    (LLMManualTestCaseWriter, CASES, "manual test cases"),
    (LLMTicketTestWriter, TESTS, "approved manual test cases"),
])
def test_each_step_sends_one_structured_request_and_validates_the_answer(agent, reply, marker):
    seen = []

    result = agent(model(reply, seen)).write(DATA)

    assert seen[0]["response_format"]["type"] == "json_schema"
    assert [m["role"] for m in seen[0]["messages"]] == ["system", "user"]
    assert marker in seen[0]["messages"][0]["content"]
    assert json.loads(seen[0]["messages"][1]["content"])["card"]["title"] == "TX-1"
    assert result.model_dump() == type(result).model_validate(reply).model_dump()


def test_an_answer_that_breaks_the_schema_is_rejected():
    with pytest.raises(StructuredOutputValidationError):
        LLMManualTestCaseWriter(model(BROKEN, [])).write(DATA)


def test_held_out_identifiers_are_refused_before_any_model_call():
    seen = []
    data = {"card": {"title": "TX-1", "description": "see REF-007"}, "pull_request": {}}

    with pytest.raises(HeldOutDocument):
        LLMTicketTestWriter(model(TESTS, seen)).write(data)

    assert seen == []


def sequence_model(replies, seen):
    """A model that answers each request with the next reply."""
    queue = list(replies)

    def handle(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "t", "object": "chat.completion", "created": 1, "model": "fake",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(queue.pop(0))}}]})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    return ChatOpenAI(model="fake", base_url="http://local.invalid/v1", api_key="test", http_client=client)


def test_an_answer_that_breaks_the_format_is_asked_for_once_more():
    seen = []

    result = LLMManualTestCaseWriter(sequence_model([BROKEN, CASES], seen)).write(DATA)

    assert len(seen) == 2 and result.cases[0].level == "e2e"


def test_a_second_broken_answer_is_an_error():
    seen = []

    with pytest.raises(StructuredOutputValidationError):
        LLMManualTestCaseWriter(sequence_model([BROKEN, BROKEN], seen)).write(DATA)

    assert len(seen) == 2


@pytest.mark.parametrize("failures", [1, 2])
def test_ticket_writer_retries_only_provider_json_validation_error(failures):
    seen = []
    reply = {"imports": [], "tests": [], "left_out": [
        {"criterion_id": "AC-1-1", "reason": "Already covered."}
    ]}

    def handle(request):
        seen.append(json.loads(request.content))
        if len(seen) <= failures:
            return httpx.Response(400, json={"error": {
                "message": 'GroqException - {"error":{"code":"json_validate_failed"}}',
                "type": "invalid_request_error",
                "code": "400",
            }})
        return httpx.Response(200, json={
            "id": "t", "object": "chat.completion", "created": 1, "model": "fake",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(reply)}}],
        })

    client = httpx.Client(transport=httpx.MockTransport(handle))
    llm = ChatOpenAI(model="fake", base_url="http://local.invalid/v1", api_key="test",
                     http_client=client)
    writer = LLMTicketTestWriter(llm)
    if failures == 1:
        assert writer.write(DATA).left_out[0].criterion_id == "AC-1-1"
    else:
        with pytest.raises(GenerationFormatError, match="invalid JSON"):
            writer.write(DATA)

    assert len(seen) == 2
    assert all(request["max_completion_tokens"] == 2048 for request in seen)
    request = seen[0]
    request_bytes = (
        len(request["messages"][0]["content"].encode("utf-8"))
        + len(json.dumps(request["response_format"], ensure_ascii=True).encode("ascii"))
        + REQUEST_PAYLOAD_BYTES
    )
    # English text and Python source take about three bytes or more per token.
    estimated_tokens = request_bytes // 3 + request["max_completion_tokens"] + 512
    assert estimated_tokens <= 8000  # tokens per minute of the default model


def test_ticket_writer_does_not_retry_other_bad_requests():
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(400, json={"error": {
            "message": "Unsupported model", "type": "invalid_request_error", "code": "400",
        }})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    llm = ChatOpenAI(model="fake", base_url="http://local.invalid/v1", api_key="test",
                     http_client=client)
    with pytest.raises(OpenAIInvalidRequestError):
        LLMTicketTestWriter(llm).write(DATA)
    assert len(seen) == 1


def test_ticket_writer_waits_and_retries_rate_limit(monkeypatch):
    seen, delays = [], []
    monkeypatch.setattr("backend.api.assistant_api.agents.trello_agents.time.sleep", delays.append)

    def handle(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(429, headers={"retry-after": "5"}, json={"error": {
                "message": "Token rate limit reached", "type": "tokens", "code": "rate_limit_exceeded",
            }})
        return httpx.Response(200, json={
            "id": "t", "object": "chat.completion", "created": 1, "model": "fake",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps({"imports": [], "tests": [], "left_out": []}),
            }}],
        })

    client = httpx.Client(transport=httpx.MockTransport(handle))
    llm = ChatOpenAI(model="fake", base_url="http://local.invalid/v1", api_key="test",
                     http_client=client, max_retries=0)
    LLMTicketTestWriter(llm).write(DATA)
    assert len(seen) == 2
    assert delays == [5]


def test_rate_limit_retry_is_available_after_invalid_json(monkeypatch):
    seen, delays = [], []
    monkeypatch.setattr("backend.api.assistant_api.agents.trello_agents.time.sleep", delays.append)

    def handle(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(400, json={"error": {
                "message": '{"code":"json_validate_failed"}', "type": "invalid_request_error",
            }})
        if len(seen) == 2:
            return httpx.Response(429, headers={"retry-after": "5"}, json={"error": {
                "message": "Token rate limit reached", "type": "tokens",
            }})
        return httpx.Response(200, json={
            "id": "t", "object": "chat.completion", "created": 1, "model": "fake",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps({"imports": [], "tests": [], "left_out": []}),
            }}],
        })

    client = httpx.Client(transport=httpx.MockTransport(handle))
    llm = ChatOpenAI(model="fake", base_url="http://local.invalid/v1", api_key="test",
                     http_client=client, max_retries=0)
    LLMTicketTestWriter(llm).write(DATA)
    assert len(seen) == 3
    assert delays == [5]
