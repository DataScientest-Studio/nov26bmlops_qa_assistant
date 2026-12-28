from operator import add
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from typing import Annotated, Any, Literal, TypedDict


# CodeAnalysisRequest
class CodeAnalysisRequest(BaseModel):
    code: str = Field(description="Python code to be analyzed")
    session_id: str = Field(description="Session ID for the code analysis request")


class CodeAnalysisResult(BaseModel):
    is_optimal: bool = Field(description="Indicates if the code is optimal")
    issues: str = Field(description="Identified issues in the code")
    improvements: str = Field(description="Suggested improvements for the code")

    @field_validator("issues", "improvements")
    @classmethod
    def replace_empty_analysis_text(cls, value: str) -> str:
        return value if value.strip() else "none"


# UnitTestGenerationRequest
class UnitTestGenerationRequest(BaseModel):
    function: str = Field(description="Python function for which to generate a test")
    session_id: str = Field(
        description="Session ID for the unit test generation request"
    )


# GeneratedTestResult
class GeneratedTestResult(BaseModel):
    test: str = Field(description="Generated pytest unit test")


# TestExplanationRequest
class TestExplanationRequest(BaseModel):
    test: str = Field(description="Pytest unit test to be explained")
    session_id: str = Field(description="Session ID for the test explanation request")


# TestExplanationResult
class TestExplanationResult(BaseModel):
    explanation: str = Field(
        description="Detailed and pedagogical explanation of the test"
    )


# FreeConversationResult
class FreeConversationResponse(BaseModel):
    response: str = Field(description="Response from the LLM for free conversation")


class Finding(BaseModel):
    category: Literal["ambiguity", "missing_information", "contradiction"]
    criterion_id: str | None
    explanation: str = Field(min_length=1)
    question: str = Field(min_length=1)
    spec_indices: list[int]


class Assessment(BaseModel):
    summary: str = Field(min_length=1)
    findings: list[Finding]


# FullPipelineRequest
class FullPipelineRequest(BaseModel):
    code: str = Field(
        description="Python code to be analyzed and for which to generate a test, in case it is not optimal"
    )
    session_id: str = Field(description="Session ID for the full pipeline request")


class ChatInput(BaseModel):
    message: str = Field(description="Message for chat with the LLM")
    config: dict = Field(description="Configuration for the chat session with the LLM")


class HistoryInput(BaseModel):
    history_type: str = Field(description="Type of chat history to retrieve")
    session_id: str = Field(description="Session ID for retrieving chat history")


class PipelineHistoryState(TypedDict, total=False):
    entry: dict
    history: Annotated[list[dict], add]


# Legacy review/scenario output and direct ticket-to-pytest output.
class ReviewNote(BaseModel):
    severity: Literal["info", "risk", "blocker"]
    criterion_id: str | None
    note: str = Field(min_length=1)


class CodeReview(BaseModel):
    summary: str = Field(min_length=1)
    notes: list[ReviewNote]
    questions: list[str]


class Scenario(BaseModel):
    id: str = Field(pattern=r"^S\d+$")
    criterion_id: str = Field(pattern=r"^AC-\d+-\d+$")
    title: str = Field(min_length=1)
    level: Literal["unit", "integration", "e2e"]
    preconditions: list[str]
    steps: list[str] = Field(min_length=1)
    expected: str = Field(min_length=1)
    basis: str = Field(min_length=1)


class ScenarioSet(BaseModel):
    scenarios: list[Scenario]
    questions: list[str]


class ManualTestCase(BaseModel):
    title: str = Field(min_length=1)
    level: Literal["integration", "e2e"]
    criterion_id: str | None = None
    criterion: str = Field(min_length=1)
    preconditions: list[str]
    steps: list[str] = Field(min_length=1)
    expected: str = Field(min_length=1)
    basis: str = Field(min_length=1)

    @field_validator("title", "criterion", "expected", "basis")
    @classmethod
    def require_nonblank_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("criterion_id", mode="before")
    @classmethod
    def normalize_criterion_id(cls, value: str | None) -> str | None:
        return value.strip() or None if isinstance(value, str) else value

    @field_validator("preconditions", "steps")
    @classmethod
    def normalize_instructions(cls, value: list[str], info: ValidationInfo) -> list[str]:
        cleaned = [item.strip() for item in value if item.strip()]
        if info.field_name == "steps" and not cleaned:
            raise ValueError("at least one nonblank step is required")
        return cleaned


class ManualTestCaseSet(BaseModel):
    cases: list[ManualTestCase]
    questions: list[str]


class DuplicateCaseMatch(BaseModel):
    case_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class DuplicateCaseMatches(BaseModel):
    matches: list[DuplicateCaseMatch]


class GeneratedTest(BaseModel):
    scenario_id: str = Field(pattern=r"^S\d+$")
    criterion_id: str = Field(pattern=r"^AC-\d+-\d+$")
    code: str = Field(min_length=1)


class LeftOutScenario(BaseModel):
    scenario_id: str = Field(pattern=r"^S\d+$")
    reason: str = Field(min_length=1)


class GeneratedTests(BaseModel):
    imports: list[str]
    tests: list[GeneratedTest]
    left_out: list[LeftOutScenario]

    @model_validator(mode="before")
    @classmethod
    def drop_stray_items(cls, data: Any) -> Any:
        """Models sometimes spill a key into a list ("tests": [{...}, "left_out", ":", []]).

        The advertised schema stays strict; only items that are not objects are dropped, so
        every real test is kept and a scenario that lost its test is reported as left out.
        """
        if not isinstance(data, dict):
            return data
        data = {**data}
        for key in ("tests", "left_out"):
            if isinstance(data.get(key), list):
                data[key] = [item for item in data[key] if isinstance(item, dict | BaseModel)]
        data.setdefault("left_out", [])
        return data


class GeneratedCriterionTest(BaseModel):
    criterion_id: str = Field(pattern=r"^AC-\d+-\d+$")
    code: str = Field(min_length=1)


class OmittedCriterion(BaseModel):
    criterion_id: str = Field(pattern=r"^AC-\d+-\d+$")
    reason: str = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def require_nonblank_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class GeneratedCriterionTests(BaseModel):
    imports: list[str]
    tests: list[GeneratedCriterionTest]
    left_out: list[OmittedCriterion]

    @model_validator(mode="before")
    @classmethod
    def drop_stray_items(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        data = {**data}
        for key in ("tests", "left_out"):
            if isinstance(data.get(key), list):
                data[key] = [
                    item for item in data[key] if isinstance(item, dict | BaseModel)
                ]
        data.setdefault("left_out", [])
        return data

