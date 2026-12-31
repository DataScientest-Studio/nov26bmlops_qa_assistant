"""Model adapters for the Trello trigger: manual test cases and test code."""

import json
import math
import re
import time
from typing import TypeVar

from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy, StructuredOutputValidationError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models.base import OpenAIInvalidRequestError
from openai import RateLimitError
from pydantic import BaseModel

from backend.api.assistant_api.core.schemas import (
    DuplicateCaseMatches,
    GeneratedCriterionTests,
    ManualTestCaseSet,
)
from backend.api.assistant_api.prompts.prompts import (
    duplicate_case_prompt,
    manual_test_case_prompt,
    ticket_test_code_prompt,
)
from backend.api.assistant_api.store.documents import refuse_held_out

T = TypeVar("T", bound=BaseModel)
ATTEMPTS = 2  # one repeat after an answer that does not fit the schema
TEST_OUTPUT_TOKENS = 2048


class TestGenerationFormatError(Exception):
    """The provider repeatedly failed to produce structured test output."""


class TestGenerationRateLimitError(Exception):
    """The provider could not accept the test-generation requests."""


class _StructuredStep:
    def __init__(
        self, model: BaseChatModel, prompt: ChatPromptTemplate, schema: type[T],
        *, retry_provider_json: bool = False, retry_model: BaseChatModel | None = None,
        retry_instruction: str | None = None,
    ) -> None:
        self._prompt = prompt
        self._schema = schema
        self._retry_provider_json = retry_provider_json
        self._retry_instruction = retry_instruction
        self._agent = create_agent(
            model=model,
            tools=[],
            system_prompt=prompt.messages[0].format(),
            response_format=ProviderStrategy(schema),
        )
        self._retry_agent = (
            create_agent(
                model=retry_model,
                tools=[],
                system_prompt=prompt.messages[0].format(),
                response_format=ProviderStrategy(schema),
            )
            if retry_model is not None else self._agent
        )

    def run(self, data: dict) -> T:
        payload = json.dumps(data, ensure_ascii=True)
        refuse_held_out("trello", payload)
        messages = self._prompt.format_messages(payload=payload)
        request_messages = messages[1:]
        agent = self._agent
        attempt = 0
        rate_limit_retried = False
        while attempt < ATTEMPTS:
            try:
                response = agent.invoke({"messages": request_messages})
            except StructuredOutputValidationError:
                attempt += 1
                if attempt == ATTEMPTS:
                    raise
                agent = self._retry_agent
                if self._retry_instruction:
                    request_messages = [
                        *messages[1:], HumanMessage(content=self._retry_instruction)
                    ]
                continue
            except OpenAIInvalidRequestError as exc:
                if not self._retry_provider_json or not re.search(
                    r'["\']code["\']\s*:\s*["\']json_validate_failed["\']',
                    str(exc),
                ):
                    raise
                attempt += 1
                if attempt == ATTEMPTS:
                    raise TestGenerationFormatError(
                        "The model repeatedly returned invalid JSON while generating tests."
                    ) from exc
                continue
            except RateLimitError as exc:
                if not self._retry_provider_json:
                    raise
                if rate_limit_retried:
                    raise TestGenerationRateLimitError(
                        "The model rate limit was reached while generating tests; try again later."
                    ) from exc
                rate_limit_retried = True
                retry_after = exc.response.headers.get("retry-after", "60")
                try:
                    delay = float(retry_after)
                except ValueError:
                    delay = 60
                time.sleep(min(max(delay, 1), 60) if math.isfinite(delay) else 60)
                continue
            return self._schema.model_validate(response["structured_response"])
        raise AssertionError("unreachable")


class LLMManualTestCaseWriter:
    def __init__(self, model: BaseChatModel, *, retry_model: BaseChatModel | None = None) -> None:
        self._step = _StructuredStep(
            model, manual_test_case_prompt, ManualTestCaseSet, retry_model=retry_model,
            retry_instruction=(
                "The previous response did not match the required schema. Return a corrected "
                "response with only complete test case objects in the cases array; do not use "
                "empty strings or null as placeholders. If there are no cases, use an empty array."
            ),
        )

    def write(self, data: dict) -> ManualTestCaseSet:
        return self._step.run(data)


class LLMTestCaseDuplicateFinder:
    def __init__(self, model: BaseChatModel) -> None:
        self._step = _StructuredStep(model, duplicate_case_prompt, DuplicateCaseMatches)

    def find(self, data: dict) -> DuplicateCaseMatches:
        return self._step.run(data)


class LLMTicketTestWriter:
    def __init__(self, model: BaseChatModel) -> None:
        if isinstance(model, ChatOpenAI):
            model = model.model_copy(
                update={"max_tokens": min(model.max_tokens or TEST_OUTPUT_TOKENS, TEST_OUTPUT_TOKENS)}
            )
        self._step = _StructuredStep(
            model, ticket_test_code_prompt, GeneratedCriterionTests, retry_provider_json=True
        )

    def write(self, data: dict) -> GeneratedCriterionTests:
        return self._step.run(data)
