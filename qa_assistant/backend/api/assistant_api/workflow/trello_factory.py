"""Wire the Trello trigger from settings."""

from dataclasses import dataclass

from backend.adapters.github.pulls import GitHubClient
from backend.adapters.github.runs import GitHubRuns
from backend.adapters.trello.client import TrelloClient
from backend.adapters.trello.models import Board
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.rag.index import MeilisearchIndex
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.manual_test_cases import ManualTestCaseStore
from backend.api.assistant_api.store.ticket_tests import TicketTestStore
from backend.api.assistant_api.store.trello import TrelloActionStore
from backend.api.assistant_api.workflow.factory import build_retriever
from backend.api.assistant_api.workflow.ticket_tests import TicketTestRunner
from backend.api.assistant_api.workflow.trello_test_cases import ManualTestCasePipeline
from backend.api.assistant_api.workflow.trello_test_generation import TrelloTestGeneration


@dataclass(frozen=True)
class TrelloRuntime:
    automation: TrelloTestGeneration
    api_secret: str
    callback_url: str
    test_cases: ManualTestCasePipeline | None = None
    in_progress: str = "In Progress"
    ready_for_test: str = "Ready for test"
    board: Board | None = None
    test_runs: TicketTestRunner | None = None


def build_trello(settings: Settings) -> TrelloRuntime | None:
    """The live trigger, or None when TRELLO_ENABLED is off."""
    if not settings.trello_enabled:
        return None
    from backend.api.assistant_api.agents.trello_agents import (
        LLMManualTestCaseWriter,
        LLMTestCaseDuplicateFinder,
        LLMTicketTestWriter,
    )
    from backend.api.assistant_api.core.clients import create_meili_client
    from backend.api.assistant_api.core.llm import get_llm

    key = settings.trello_api_key.get_secret_value()
    secret = settings.trello_api_secret.get_secret_value()
    token = settings.trello_token.get_secret_value()
    github = settings.github_token.get_secret_value() if settings.github_token else None
    model = get_llm(settings)
    board = TrelloClient(key, token, settings.trello_board_id)
    retriever = build_retriever(settings)
    if retriever is None:
        raise ValueError("TRELLO_ENABLED requires a configured RAG retriever.")
    database = Database(settings.database_path)
    cases = ManualTestCaseStore(database)
    automation = TrelloTestGeneration(
        board=board,
        pulls=GitHubClient(github),
        test_writer=LLMTicketTestWriter(model),
        actions=TrelloActionStore(database),
        retriever=retriever,
        cases=cases,
        request_bytes=settings.test_request_bytes,
        lock_path=settings.database_path.with_name(
            settings.database_path.name + ".test-generation.lock"
        ),
        in_progress=settings.trello_list_in_progress,
        ready_for_test=settings.trello_list_ready_for_test,
        test_dir=settings.generated_test_dir,
        secrets=tuple(value for value in (key, secret, token, github) if value),
    )
    test_cases = ManualTestCasePipeline(
        store=cases,
        board=board,
        writer=LLMManualTestCaseWriter(
            model,
            retry_model=(
                get_llm(settings, bypass_cache=True)
                if settings.proxy_url is not None and settings.proxy_key is not None
                else None
            ),
        ),
        duplicate_finder=LLMTestCaseDuplicateFinder(model),
        retriever=retriever,
        index=MeilisearchIndex(create_meili_client(), settings.meili_index),
        in_progress=settings.trello_list_in_progress,
        lock_path=settings.database_path.with_name(
            settings.database_path.name + ".trello-test-cases.lock"
        ),
    )
    test_runs = None
    if settings.ticket_test_repository:
        test_runs = TicketTestRunner(
            store=TicketTestStore(database),
            board=board,
            pulls=GitHubClient(github),
            runs=GitHubRuns(github),
            repository=settings.ticket_test_repository,
            workflow=settings.ticket_test_workflow,
            lock_path=settings.database_path.with_name(
                settings.database_path.name + ".ticket-tests.lock"
            ),
            in_progress=settings.trello_list_in_progress,
            ready_for_test=settings.trello_list_ready_for_test,
        )
    return TrelloRuntime(
        automation=automation,
        api_secret=secret,
        callback_url=settings.trello_callback_url,
        test_cases=test_cases,
        in_progress=settings.trello_list_in_progress,
        ready_for_test=settings.trello_list_ready_for_test,
        board=board,
        test_runs=test_runs,
    )
