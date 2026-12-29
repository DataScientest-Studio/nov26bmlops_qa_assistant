import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from backend.api.assistant_api.core.logging import configure_logging
from backend.api.assistant_api.observability.http import instrument
from backend.api.assistant_api.observability.metrics import metrics
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.rag.github_done import GitHubDoneWorker
from backend.api.assistant_api.rag.trello_done import TrelloDoneWorker
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.routes import (
    analyze,
    chat,
    documents,
    explain_test,
    full_pipeline,
    generate_test,
    github_webhook,
    history,
    monitoring,
    reviews,
    test_cases,
    tickets,
    trello,
)
from backend.api.assistant_api.workflow.github_reviews import GitHubReviewWorker, get_github_review_queue
from backend.api.assistant_api.workflow.trello_reviews import TrelloReviewWorker, get_trello_review_queue
from backend.api.assistant_api.workflow.trello_test_cases import TrelloTestCaseWorker
from backend.api.assistant_api.workflow.ticket_tests import TicketTestWorker
from backend.api.assistant_api.workflow.trello_test_generation import TrelloTestGenerationWorker


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    worker = None
    done_worker = None
    trello_worker = None
    trello_test_case_worker = None
    trello_done_worker = None
    ticket_test_worker = None
    generation_worker = None
    settings = Settings.from_env()
    if settings.github_enabled and settings.rag_enabled and not os.getenv(
        "GITHUB_PROJECT_STATUS_FIELD_ID", ""
    ).strip():
        raise ValueError("GITHUB_ENABLED and RAG_ENABLED require GITHUB_PROJECT_STATUS_FIELD_ID")
    if settings.github_enabled and settings.github_review_enabled:
        worker = GitHubReviewWorker(get_github_review_queue())
        worker.start()
    if (
        settings.github_enabled and settings.rag_enabled
    ):
        done_worker = GitHubDoneWorker(Database(settings.database_path), settings.database_path)
        done_worker.start()
    if settings.trello_review_enabled:
        trello_worker = TrelloReviewWorker(get_trello_review_queue())
        trello_worker.start()
    if settings.trello_enabled:
        runtime = trello.get_trello()
        if runtime is not None and runtime.test_cases is not None:
            trello_test_case_worker = TrelloTestCaseWorker(
                runtime.test_cases, runtime.test_cases.store
            )
            trello_test_case_worker.start()
        if runtime is not None and runtime.test_runs is not None:
            ticket_test_worker = TicketTestWorker(runtime.test_runs)
            ticket_test_worker.start()
        if runtime is not None:
            generation_worker = TrelloTestGenerationWorker(runtime.automation)
            generation_worker.start()
    if settings.trello_enabled and settings.rag_enabled:
        trello_done_worker = TrelloDoneWorker(Database(settings.database_path), settings.database_path)
        trello_done_worker.start()
    try:
        yield
    finally:
        if worker is not None:
            worker.stop()
        if done_worker is not None:
            done_worker.stop()
        if trello_worker is not None:
            trello_worker.stop()
        if trello_test_case_worker is not None:
            trello_test_case_worker.stop()
        if trello_done_worker is not None:
            trello_done_worker.stop()
        if ticket_test_worker is not None:
            ticket_test_worker.stop()
        if generation_worker is not None:
            generation_worker.stop()


app = FastAPI(
    title="Assistant API",
    description="API for interacting with the assistant",
    version="1.0.0",
    lifespan=lifespan,
)

instrument(app, metrics)

app.include_router(analyze.router, tags=["Legacy POC Features"])
app.include_router(generate_test.router, tags=["Legacy POC Features"])
app.include_router(explain_test.router, tags=["Legacy POC Features"])
app.include_router(full_pipeline.router, tags=["Legacy POC Features"])
app.include_router(chat.router, tags=["chat"])
app.include_router(history.router, tags=["history"])
app.include_router(tickets.router, tags=["tickets"])
app.include_router(github_webhook.router, tags=["github"])
app.include_router(reviews.router, tags=["reviews"])
app.include_router(test_cases.router, tags=["test-cases"])
app.include_router(documents.router, tags=["documents"])
app.include_router(monitoring.router, tags=["monitoring"])
app.include_router(trello.router, tags=["trello"])