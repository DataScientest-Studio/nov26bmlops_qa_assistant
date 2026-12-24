import json

import httpx
import pytest
from langchain_openai import ChatOpenAI
from langchain.agents.structured_output import StructuredOutputValidationError

from backend.api.assistant_api.agents.trello_agents import (
    LLMCodeReviewer,
    LLMScenarioWriter,
    LLMTestWriter,
)
from backend.api.assistant_api.store.documents import HeldOutDocument


def model(reply, seen):
    def handle(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "t", "object": "chat.completion", "created": 1, "model": "fake",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(reply)}}]})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    return ChatOpenAI(model="fake", base_url="http://local.invalid/v1", api_key="test", http_client=client)


REVIEW = {"summary": "ok", "notes": [{"severity": "info", "criterion_id": "AC-1-1", "note": "n"}],
          "questions": ["q"]}
SCENARIOS = {"scenarios": [{"id": "S1", "criterion_id": "AC-1-1", "title": "t", "level": "unit",
                            "preconditions": [], "steps": ["s"], "expected": "e", "basis": "b"}],
             "questions": []}
TESTS = {"imports": ["import pytest"],
         "tests": [{"scenario_id": "S1", "criterion_id": "AC-1-1", "code": "def test_a():\n    pass\n"}],
         "left_out": [{"scenario_id": "S2", "reason": "the function is not in the payload"}]}
DATA = {"card": {"title": "TX-1", "description": "AC-1-1: x"}, "pull_request": {"files": []}}


@pytest.mark.parametrize("agent,reply,call,marker", [
    (LLMCodeReviewer, REVIEW, "review", "reviewing a pull request"),
    (LLMScenarioWriter, SCENARIOS, "write", "writing test scenarios"),
    (LLMTestWriter, TESTS, "write", "write pytest tests"),
])
def test_each_step_sends_one_structured_request_and_validates_the_answer(agent, reply, call, marker):
    seen = []

    result = getattr(agent(model(reply, seen)), call)(DATA)

    assert seen[0]["response_format"]["type"] == "json_schema"
    assert [m["role"] for m in seen[0]["messages"]] == ["system", "user"]
    assert marker in seen[0]["messages"][0]["content"]
    assert json.loads(seen[0]["messages"][1]["content"])["card"]["title"] == "TX-1"
    assert result.model_dump() == type(result).model_validate(reply).model_dump()


def test_an_answer_that_breaks_the_schema_is_rejected():
    bad = {**SCENARIOS, "scenarios": [{**SCENARIOS["scenarios"][0], "id": "case one"}]}

    with pytest.raises(StructuredOutputValidationError):
        LLMScenarioWriter(model(bad, [])).write(DATA)


def test_held_out_identifiers_are_refused_before_any_model_call():
    seen = []
    data = {"card": {"title": "TX-1", "description": "see REF-007"}, "pull_request": {}}

    with pytest.raises(HeldOutDocument):
        LLMCodeReviewer(model(REVIEW, seen)).review(data)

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


def test_stray_items_inside_the_tests_list_are_dropped_and_real_tests_are_kept():
    spilled = {"imports": [], "tests": [TESTS["tests"][0], "left_out", ":", []]}

    result = LLMTestWriter(model(spilled, [])).write(DATA)

    assert [t.scenario_id for t in result.tests] == ["S1"] and result.left_out == []


def test_an_answer_that_breaks_the_format_is_asked_for_once_more():
    seen = []
    bad = {**SCENARIOS, "scenarios": [{**SCENARIOS["scenarios"][0], "id": "case one"}]}

    result = LLMScenarioWriter(sequence_model([bad, SCENARIOS], seen)).write(DATA)

    assert len(seen) == 2 and result.scenarios[0].id == "S1"


def test_a_second_broken_answer_is_an_error():
    seen = []
    bad = {**SCENARIOS, "scenarios": [{**SCENARIOS["scenarios"][0], "id": "case one"}]}

    with pytest.raises(StructuredOutputValidationError):
        LLMScenarioWriter(sequence_model([bad, bad], seen)).write(DATA)

    assert len(seen) == 2
