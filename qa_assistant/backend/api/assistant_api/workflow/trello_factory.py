"""Wire the Trello trigger from settings."""

from dataclasses import dataclass

from backend.adapters.github.pulls import GitHubClient
from backend.adapters.trello.client import TrelloClient
from backend.adapters.trello.models import Board
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.rag.index import MeilisearchIndex
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.manual_test_cases import ManualTestCaseStore
from backend.api.assistant_api.store.trello import TrelloActionStore
from backend.api.assistant_api.workflow.factory import build_retriever
from backend.api.assistant_api.workflow.trello import RetrieverSpecSource, TrelloAutomation
from backend.api.assistant_api.workflow.trello_test_cases import ManualTestCasePipeline


@dataclass(frozen=True)
class TrelloRuntime:
    automation: TrelloAutomation
    api_secret: str
    callback_url: str
    test_cases: ManualTestCasePipeline | None = None
    in_progress: str = "In Progress"
    ready_for_test: str = "Ready for test"
    board: Board | None = None


def build_trello(settings: Settings) -> TrelloRuntime | None:
    """The live trigger, or None when TRELLO_ENABLED is off."""
    if not settings.trello_enabled:
        return None
    from backend.api.assistant_api.agents.trello_agents import (
        LLMCodeReviewer,
        LLMManualTestCaseWriter,
        LLMScenarioWriter,
        LLMTestCaseDuplicateFinder,
        LLMTestWriter,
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
    automation = TrelloAutomation(
        board=board,
        pulls=GitHubClient(github),
        reviewer=LLMCodeReviewer(model),
        scenario_writer=LLMScenarioWriter(model),
        test_writer=LLMTestWriter(model),
        actions=TrelloActionStore(database),
        spec=RetrieverSpecSource(retriever),
        in_progress=settings.trello_list_in_progress,
        ready_for_test=settings.trello_list_ready_for_test,
        test_dir=settings.generated_test_dir,
        secrets=tuple(value for value in (key, secret, token, github) if value),
    )
    test_cases = ManualTestCasePipeline(
        store=ManualTestCaseStore(database),
        board=board,
        writer=LLMManualTestCaseWriter(model),
        duplicate_finder=LLMTestCaseDuplicateFinder(model),
        retriever=retriever,
        index=MeilisearchIndex(create_meili_client(), settings.meili_index),
        in_progress=settings.trello_list_in_progress,
        lock_path=settings.database_path.with_name(
            settings.database_path.name + ".trello-test-cases.lock"
        ),
        hybrid_enabled=settings.rag_hybrid_enabled,
    )
    return TrelloRuntime(
        automation=automation,
        api_secret=secret,
        callback_url=settings.trello_callback_url,
        test_cases=test_cases,
        in_progress=settings.trello_list_in_progress,
        ready_for_test=settings.trello_list_ready_for_test,
        board=board,
    )
