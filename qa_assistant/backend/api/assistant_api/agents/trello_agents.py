"""Model adapters for the Trello trigger: code review, scenarios and test code."""

import json
from typing import TypeVar

from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy, StructuredOutputValidationError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel

from backend.api.assistant_api.core.schemas import (
    CodeReview,
    DuplicateCaseMatches,
    GeneratedTests,
    ManualTestCaseSet,
    ScenarioSet,
)
from backend.api.assistant_api.prompts.prompts import (
    code_review_prompt,
    duplicate_case_prompt,
    manual_test_case_prompt,
    scenario_prompt,
    test_code_prompt,
)
from backend.api.assistant_api.store.documents import refuse_held_out

T = TypeVar("T", bound=BaseModel)
ATTEMPTS = 2  # one repeat after an answer that does not fit the schema


class _StructuredStep:
    def __init__(self, model: BaseChatModel, prompt: ChatPromptTemplate, schema: type[T]) -> None:
        self._prompt = prompt
        self._schema = schema
        self._agent = create_agent(
            model=model,
            tools=[],
            system_prompt=prompt.messages[0].format(),
            response_format=ProviderStrategy(schema),
        )

    def run(self, data: dict) -> T:
        payload = json.dumps(data, ensure_ascii=True)
        refuse_held_out("trello", payload)
        messages = self._prompt.format_messages(payload=payload)
        for attempt in range(ATTEMPTS):
            try:
                response = self._agent.invoke({"messages": messages[1:]})
            except StructuredOutputValidationError:
                # the model answered in a broken format; a second answer is usually well formed
                if attempt + 1 == ATTEMPTS:
                    raise
                continue
            return self._schema.model_validate(response["structured_response"])
        raise AssertionError("unreachable")


class LLMCodeReviewer:
    def __init__(self, model: BaseChatModel) -> None:
        self._step = _StructuredStep(model, code_review_prompt, CodeReview)

    def review(self, data: dict) -> CodeReview:
        return self._step.run(data)


class LLMScenarioWriter:
    def __init__(self, model: BaseChatModel) -> None:
        self._step = _StructuredStep(model, scenario_prompt, ScenarioSet)

    def write(self, data: dict) -> ScenarioSet:
        return self._step.run(data)


class LLMManualTestCaseWriter:
    def __init__(self, model: BaseChatModel) -> None:
        self._step = _StructuredStep(model, manual_test_case_prompt, ManualTestCaseSet)

    def write(self, data: dict) -> ManualTestCaseSet:
        return self._step.run(data)


class LLMTestCaseDuplicateFinder:
    def __init__(self, model: BaseChatModel) -> None:
        self._step = _StructuredStep(model, duplicate_case_prompt, DuplicateCaseMatches)

    def find(self, data: dict) -> DuplicateCaseMatches:
        return self._step.run(data)


class LLMTestWriter:
    def __init__(self, model: BaseChatModel) -> None:
        self._step = _StructuredStep(model, test_code_prompt, GeneratedTests)

    def write(self, data: dict) -> GeneratedTests:
        return self._step.run(data)
