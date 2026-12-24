"""Wire the Trello trigger from settings."""

from dataclasses import dataclass

from backend.adapters.github.pulls import GitHubClient
from backend.adapters.trello.client import TrelloClient
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.trello import TrelloActionStore
from backend.api.assistant_api.workflow.factory import build_retriever
from backend.api.assistant_api.workflow.trello import RetrieverSpecSource, TrelloAutomation


@dataclass(frozen=True)
class TrelloRuntime:
    automation: TrelloAutomation
    api_secret: str
    callback_url: str


def build_trello(settings: Settings) -> TrelloRuntime | None:
    """The live trigger, or None when TRELLO_ENABLED is off."""
    if not settings.trello_enabled:
        return None
    from backend.api.assistant_api.agents.trello_agents import (
        LLMCodeReviewer,
        LLMScenarioWriter,
        LLMTestWriter,
    )
    from backend.api.assistant_api.core.llm import get_llm

    key = settings.trello_api_key.get_secret_value()
    secret = settings.trello_api_secret.get_secret_value()
    token = settings.trello_token.get_secret_value()
    github = settings.github_token.get_secret_value() if settings.github_token else None
    model = get_llm(settings)
    automation = TrelloAutomation(
        board=TrelloClient(key, token, settings.trello_board_id),
        pulls=GitHubClient(github),
        reviewer=LLMCodeReviewer(model),
        scenario_writer=LLMScenarioWriter(model),
        test_writer=LLMTestWriter(model),
        actions=TrelloActionStore(Database(settings.database_path)),
        spec=RetrieverSpecSource(build_retriever(settings)),
        in_progress=settings.trello_list_in_progress,
        ready_for_test=settings.trello_list_ready_for_test,
        test_dir=settings.generated_test_dir,
        secrets=tuple(value for value in (key, secret, token, github) if value),
    )
    return TrelloRuntime(automation, secret, settings.trello_callback_url)
