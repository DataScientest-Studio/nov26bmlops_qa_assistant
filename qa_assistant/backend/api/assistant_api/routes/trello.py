"""Receiver of the Trello board webhook.

Trello calls this URL without our login, so the request is trusted only when its signature
checks out. The answer is immediate; the review and the test writing run in the background.
"""

import json
import logging
import os
import sqlite3
from functools import lru_cache

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from backend.adapters.trello.models import TrelloError, parse_event, verify_signature
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.workflow.trello_factory import TrelloRuntime, build_trello
from backend.api.assistant_api.rag.trello_done import request_done_sync
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.manual_test_cases import CaseConflictError
from backend.api.assistant_api.workflow.trello_reviews import get_trello_review_queue

router = APIRouter()
logger = logging.getLogger("qa_assistant.trello_webhook")


@lru_cache
def get_trello() -> TrelloRuntime | None:
    return build_trello(Settings.from_env())


def enabled(runtime: TrelloRuntime | None = Depends(get_trello)) -> TrelloRuntime:
    if runtime is None:
        raise HTTPException(status_code=503, detail="The Trello trigger is not enabled.")
    return runtime


@router.head("/trello/webhook")
def check_webhook(_: TrelloRuntime = Depends(enabled)) -> Response:
    """Trello sends HEAD while it creates the webhook and expects 200."""
    return Response(status_code=200)


@router.post("/trello/webhook")
async def receive_webhook(
    request: Request,
    runtime: TrelloRuntime = Depends(enabled),
    x_trello_webhook: str | None = Header(default=None),
) -> dict:
    body = await request.body()
    if not verify_signature(body, x_trello_webhook, runtime.callback_url, runtime.api_secret):
        raise HTTPException(status_code=401, detail="Invalid signature.")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="The body is not JSON.") from exc
    event = parse_event(payload)
    if event is None:
        return {"status": "ignored"}
    if event.kind == "card_moved":
        logger.info(
            "Trello card list changed action_id=%s card_id=%s from=%r to=%r",
            event.action_id, event.card_id, event.list_before, event.list_after,
        )
    enabled_flag = lambda name: os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}
    if enabled_flag("TRELLO_ENABLED") and enabled_flag("RAG_ENABLED") and event.kind == "card_moved":
        try:
            settings = Settings.from_env()
            request_done_sync(Database(settings.database_path))
        except (sqlite3.Error, OSError) as exc:
            logger.error("Trello Done synchronization enqueue failed error_type=%s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="Trello Done synchronization queue unavailable") from exc
    if (enabled_flag("TRELLO_REVIEW_ENABLED") and event.kind == "card_moved"
            and event.list_before == "Draft" and event.list_after == "To Do"):
        if runtime.board is None:
            raise HTTPException(
                status_code=503,
                detail="The Trello board is unavailable for review eligibility checks.",
            )
        try:
            card = runtime.board.card(event.card_id)
        except TrelloError as exc:
            logger.error(
                "Trello review eligibility check failed action_id=%s card_id=%s",
                event.action_id,
                event.card_id,
            )
            raise HTTPException(
                status_code=503,
                detail="Trello review eligibility check unavailable.",
            ) from exc
        if "Refinement_Completed" in card.labels:
            logger.info(
                "Trello review ignored for Refinement_Completed card action_id=%s card_id=%s",
                event.action_id,
                event.card_id,
            )
            return {"status": "ignored"}
        try:
            state = get_trello_review_queue().enqueue(event)
        except ValueError as exc:
            logger.error("Trello review action ID conflicts with an existing card action_id=%s", event.action_id)
            raise HTTPException(status_code=409, detail="Trello action ID conflict") from exc
        except (sqlite3.Error, OSError) as exc:
            logger.error("Trello review enqueue failed action_id=%s error_type=%s",
                         event.action_id, type(exc).__name__)
            raise HTTPException(status_code=503, detail="Trello review queue unavailable") from exc
        logger.info("Trello review queued action_id=%s card_id=%s queue_state=%s",
                    event.action_id, event.card_id, state)
        return {"status": "accepted"}
    if (
        event.kind == "card_moved"
        and event.list_before == "To Do"
        and event.list_after == runtime.in_progress
    ):
        if runtime.test_cases is None:
            raise HTTPException(status_code=503, detail="The Trello test-case workflow is unavailable.")
        try:
            state = runtime.test_cases.enqueue(event)
        except CaseConflictError as exc:
            logger.error("Trello test-case action ID conflict action_id=%s", event.action_id)
            raise HTTPException(status_code=409, detail="Trello action ID conflict") from exc
        except (sqlite3.Error, OSError) as exc:
            logger.error(
                "Trello test-case enqueue failed action_id=%s error_type=%s",
                event.action_id,
                type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="Trello test-case queue unavailable") from exc
        logger.info(
            "Trello test-case generation queued action_id=%s card_id=%s queue_state=%s",
            event.action_id,
            event.card_id,
            state,
        )
        return {"status": "accepted"}
    tests_queued = False
    if runtime.test_runs is not None and runtime.test_runs.relevant(event):
        try:
            state = runtime.test_runs.enqueue(event)
        except (sqlite3.Error, OSError) as exc:
            logger.error("Ticket test enqueue failed action_id=%s error_type=%s",
                         event.action_id, type(exc).__name__)
            raise HTTPException(status_code=503, detail="Ticket test queue unavailable") from exc
        logger.info("Ticket test run queued action_id=%s card_id=%s queue_state=%s",
                    event.action_id, event.card_id, state)
        tests_queued = True
    if runtime.automation.relevant(event):
        try:
            state = runtime.automation.enqueue(event)
        except (sqlite3.Error, OSError) as exc:
            logger.error("Trello test generation enqueue failed action_id=%s error_type=%s",
                         event.action_id, type(exc).__name__)
            raise HTTPException(status_code=503, detail="Test generation queue unavailable") from exc
        logger.info("Trello test generation queued action_id=%s card_id=%s queue_state=%s",
                    event.action_id, event.card_id, state)
        return {"status": "accepted"}
    if event.kind == "label_added" and event.label == "Refinement_Completed":
        logger.info(
            "Trello test-generation approval label is a prerequisite, not a trigger "
            "action_id=%s card_id=%s",
            event.action_id,
            event.card_id,
        )
        return {"status": "ignored"}
    return {"status": "accepted" if tests_queued else "ignored"}
