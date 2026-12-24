"""Receiver of the Trello board webhook.

Trello calls this URL without our login, so the request is trusted only when its signature
checks out. The answer is immediate; the review and the test writing run in the background.
"""

import json
from functools import lru_cache

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response

from backend.adapters.trello.models import parse_event, verify_signature
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.workflow.trello_factory import TrelloRuntime, build_trello

router = APIRouter()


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
    background: BackgroundTasks,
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
    if event is None or not runtime.automation.relevant(event):
        return {"status": "ignored"}
    background.add_task(runtime.automation.handle, event)
    return {"status": "accepted"}
