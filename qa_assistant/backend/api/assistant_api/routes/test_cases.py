"""Authenticated review API for manually generated Trello test cases."""

import logging
from functools import lru_cache
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from langchain.agents.structured_output import StructuredOutputValidationError
from langchain_core.exceptions import LangChainException
from pydantic import BaseModel, Field
from openai import OpenAIError

from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.core.schemas import ManualTestCase
from backend.api.assistant_api.routes.common import get_current_user
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.manual_test_cases import (
    CaseConflictError,
    ManualTestCaseStore,
)
from backend.api.assistant_api.routes.trello import get_trello
from backend.api.assistant_api.workflow.trello_test_cases import ManualTestCasePipeline

router = APIRouter(prefix="/test-cases")
logger = logging.getLogger("qa_assistant.test_cases")


class UpdateCaseRequest(BaseModel):
    revision: int = Field(gt=0)
    case: ManualTestCase


class DuplicateCheckRequest(BaseModel):
    revision: int = Field(gt=0)


class RejectionRequest(BaseModel):
    revision: int = Field(gt=0)


class ApprovalRequest(BaseModel):
    revision: int = Field(gt=0)
    reviewed_pool_version: str | None = Field(default=None, min_length=1)


class LinkDuplicateRequest(ApprovalRequest):
    reviewed_pool_version: str = Field(min_length=1)
    target_case_id: str = Field(min_length=1)


@lru_cache
def get_case_store() -> ManualTestCaseStore:
    settings = Settings.from_env()
    return ManualTestCaseStore(Database(settings.database_path))


def get_approvers() -> frozenset[str]:
    settings = Settings.from_env()
    return settings.test_case_approvers or settings.maintainers


def approver(
    user: str = Depends(get_current_user),
    allowed: frozenset[str] = Depends(get_approvers),
) -> str:
    if user not in allowed:
        raise HTTPException(
            status_code=403,
            detail="Only users listed in TEST_CASE_APPROVERS or MAINTAINERS may approve test cases.",
        )
    return user


def get_pipeline() -> ManualTestCasePipeline:
    runtime = get_trello()
    if runtime is None or runtime.test_cases is None:
        raise HTTPException(status_code=503, detail="The Trello integration is not enabled.")
    return runtime.test_cases


@router.get("")
def list_cases(
    status: Literal["draft", "approved", "linked", "rejected"] | None = None,
    user: str = Depends(get_current_user),
    store: ManualTestCaseStore = Depends(get_case_store),
) -> list[dict]:
    del user
    return store.list_cases(status)


@router.get("/generations")
def list_generations(
    user: str = Depends(get_current_user),
    store: ManualTestCaseStore = Depends(get_case_store),
) -> list[dict]:
    del user
    return store.list_generations()


@router.get("/{case_id}")
def get_case(
    case_id: str,
    user: str = Depends(get_current_user),
    store: ManualTestCaseStore = Depends(get_case_store),
) -> dict:
    del user
    case = store.get_case(case_id)
    if case is None:
        raise HTTPException(status_code=404, detail="Test case not found.")
    return case


@router.patch("/{case_id}")
def update_case(
    case_id: str,
    body: UpdateCaseRequest,
    user: str = Depends(get_current_user),
    store: ManualTestCaseStore = Depends(get_case_store),
) -> dict:
    try:
        return store.update_draft(case_id, body.case, user, body.revision)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Test case not found.") from exc
    except CaseConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{case_id}/duplicates")
def check_duplicates(
    case_id: str,
    body: DuplicateCheckRequest,
    user: str = Depends(get_current_user),
    store: ManualTestCaseStore = Depends(get_case_store),
    pipeline: ManualTestCasePipeline = Depends(get_pipeline),
) -> dict:
    case_row = store.get_case(case_id)
    if case_row is None:
        raise HTTPException(status_code=404, detail="Test case not found.")
    if case_row["status"] != "draft" or case_row["revision"] != body.revision:
        raise HTTPException(status_code=409, detail="The draft changed; reload it before checking duplicates.")
    try:
        version, matches = pipeline.find_duplicates(
            ManualTestCase.model_validate(case_row["case"])
        )
        store.record_duplicate_review(case_id, user, body.revision, version, matches)
    except (httpx.HTTPError, LangChainException, StructuredOutputValidationError, OpenAIError) as exc:
        logger.error(
            "Manual test case duplicate check failed case_id=%s error_type=%s",
            case_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502, detail="The duplicate check could not be completed."
        ) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Test case not found.") from exc
    except CaseConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        logger.error(
            "Manual test case duplicate checker returned invalid data case_id=%s error_type=%s",
            case_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502, detail="The duplicate checker returned invalid data."
        ) from exc
    current_version, approved_cases = store.approved_snapshot()
    if current_version != version:
        raise HTTPException(status_code=409, detail="The approved case pool changed; check duplicates again.")
    cases_by_id = {item["case_id"]: item for item in approved_cases}
    return {
        "case_id": case_id,
        "revision": body.revision,
        "pool_version": version,
        "matches": [
            {**cases_by_id[match["case_id"]], "reason": match["reason"]}
            for match in matches
        ],
    }


@router.post("/{case_id}/approve")
def approve_case(
    case_id: str,
    body: ApprovalRequest,
    user: str = Depends(approver),
    store: ManualTestCaseStore = Depends(get_case_store),
) -> dict:
    try:
        return store.approve(case_id, user, body.revision, body.reviewed_pool_version)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Test case not found.") from exc
    except CaseConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{case_id}/reject")
def reject_case(
    case_id: str,
    body: RejectionRequest,
    user: str = Depends(approver),
    store: ManualTestCaseStore = Depends(get_case_store),
) -> dict:
    try:
        return store.reject(case_id, user, body.revision)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Test case not found.") from exc
    except CaseConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{case_id}/link-duplicate")
def link_duplicate(
    case_id: str,
    body: LinkDuplicateRequest,
    user: str = Depends(approver),
    store: ManualTestCaseStore = Depends(get_case_store),
) -> dict:
    try:
        return store.link_duplicate(
            case_id,
            body.target_case_id,
            user,
            body.revision,
            body.reviewed_pool_version,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Test case not found.") from exc
    except CaseConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/{case_id}/retry-index")
def retry_index(
    case_id: str,
    user: str = Depends(get_current_user),
    store: ManualTestCaseStore = Depends(get_case_store),
) -> dict:
    del user
    case = store.get_case(case_id)
    if case is None:
        raise HTTPException(status_code=404, detail="Test case not found.")
    if case["status"] != "approved":
        raise HTTPException(status_code=409, detail="Only approved cases can be re-indexed.")
    if not store.retry_index(case_id):
        raise HTTPException(status_code=409, detail="This case has no failed indexing job.")
    return {"case_id": case_id, "index_state": "pending"}
