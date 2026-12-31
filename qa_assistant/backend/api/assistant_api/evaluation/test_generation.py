"""Run steps 2 and 3 of the board process for one ticket without publishing anything.

A simulated card carries the catalogue ticket and the URL of a real pull request. The model
drafts the manual cases, this command approves every draft (no human reviews them, so the
result says nothing about case quality), and the tests are written from them. The pull
request is only read; the test file is written to `--out` instead of being published.
Run the file on the pull request's branch to see what it does.

    python -m backend.api.assistant_api.evaluation.test_generation \\
        --ticket TX-107 --pull-url https://github.com/<owner>/<repo>/pull/<n> --out DIR
"""

import argparse
import json
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.adapters.github.pulls import GitHubClient, MemoryPullRequests, PullRequest
from backend.adapters.trello.client import MemoryBoard
from backend.adapters.trello.models import Attachment, BoardEvent, Card
from backend.api.assistant_api.domain.models import Ticket


class ReadOnlyPulls:
    """Reads a real pull request and records what would have been published."""

    can_write = True

    def __init__(self, source: GitHubClient) -> None:
        self._source = source
        self.recorder = MemoryPullRequests()

    def get(self, url: str) -> PullRequest:
        return self._source.get(url)

    def read_file(self, pull: PullRequest, path: str) -> str | None:
        return self._source.read_file(pull, path)

    def publish(self, pull: PullRequest, **files) -> str:
        return self.recorder.publish(pull, **files)


def card_for(ticket: Ticket, pull_url: str) -> Card:
    criteria = "\n".join(f"- {item.id}: {item.text}" for item in ticket.acceptance_criteria)
    reference = "\n".join(f"- §{section}" for section in ticket.spec_sections)
    return Card(
        id="evaluation",
        name=f"{ticket.id}: {ticket.title}",
        desc=f"### Story\n{ticket.story}\n\n### Acceptance criteria\n{criteria}\n\n"
             f"### Reference\n{reference}",
        list_name="In Progress",
        labels=("Refinement_Completed",),
        attachments=(Attachment("PR", pull_url),),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--pull-url", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    from langchain_core.callbacks import get_usage_metadata_callback

    from backend.adapters.catalog.tickets import CatalogueTicketSource
    from backend.api.assistant_api.agents.trello_agents import (
        LLMManualTestCaseWriter,
        LLMTestCaseDuplicateFinder,
        LLMTicketTestWriter,
    )
    from backend.api.assistant_api.core.config import Settings
    from backend.api.assistant_api.core.llm import get_llm
    from backend.api.assistant_api.rag.index import MemoryIndex
    from backend.api.assistant_api.store.database import Database
    from backend.api.assistant_api.store.manual_test_cases import ManualTestCaseStore
    from backend.api.assistant_api.store.trello import TrelloActionStore
    from backend.api.assistant_api.workflow.factory import build_reader, build_retriever
    from backend.api.assistant_api.workflow.trello_test_cases import ManualTestCasePipeline
    from backend.api.assistant_api.workflow.trello_test_generation import TrelloTestGeneration

    settings = Settings.from_env()
    tickets = CatalogueTicketSource(settings.catalogue_path, build_reader(settings))
    ticket = tickets.get(args.ticket)
    retriever = build_retriever(settings)
    if ticket is None or retriever is None:
        parser.error("the ticket must be in the catalogue and RAG must be enabled")
    token = settings.github_token.get_secret_value() if settings.github_token else None
    model = get_llm(settings)
    args.out.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix="qa-test-generation-") as directory, \
            get_usage_metadata_callback() as usage:
        started = time.monotonic()
        board = MemoryBoard(labels=(
            "Refinement_Completed", "TC_Gen_In_Progress", "TC_Gen_Completed", "Review_Error",
            "TC_Review_Completed",
            "blocked", "Test_Gen_In_Progress", "Test_Gen_Completed", "Test_Gen_Error",
        ))
        card = card_for(ticket, args.pull_url)
        board.add_card(card)
        database = Database(Path(directory) / "workflow.sqlite3")
        store = ManualTestCaseStore(database)
        cases = ManualTestCasePipeline(
            store, board, LLMManualTestCaseWriter(model), LLMTestCaseDuplicateFinder(model),
            retriever, MemoryIndex(), in_progress="In Progress",
            lock_path=Path(directory) / "cases.lock",
        )
        cases.enqueue(BoardEvent("evaluation-cases", "card_moved", card.id, "evaluation",
                                 list_before="To Do", list_after="In Progress"))
        while cases.run_once():
            pass
        drafts = store.list_cases("draft")
        for draft in drafts:
            store.approve(draft["case_id"], "evaluation", draft["revision"])
        while cases.run_once():  # indexing must finish before tests are written
            pass

        board.add_card(Card(card.id, card.name, card.desc, "Ready for test",
                            board.card(card.id).labels, card.attachments))
        pulls = ReadOnlyPulls(GitHubClient(token))
        generation = TrelloTestGeneration(
            board=board, pulls=pulls, test_writer=LLMTicketTestWriter(model),
            actions=TrelloActionStore(database), retriever=retriever, cases=store,
            request_bytes=settings.test_request_bytes,
        )
        outcome = generation.handle(BoardEvent(
            f"evaluation-tests-{datetime.now(UTC).isoformat()}", "card_moved", card.id,
            "evaluation", list_before="In Progress", list_after="Ready for test",
        ))
        seconds = round(time.monotonic() - started, 1)

    published = pulls.recorder.published
    for entry in published:
        for path, content in entry["files"].items():
            (args.out / Path(path).name).write_text(content, encoding="utf-8")
    summary = {
        "ticket": ticket.id,
        "model": settings.litellm_model,
        "criteria": len(ticket.acceptance_criteria),
        "cases": [{"case_id": d["case_id"], **d["case"]} for d in drafts],
        "outcome": outcome,
        "comments": [text for _, text in board.comments],
        "files": [path for entry in published for path in entry["files"]],
        "seconds": seconds,
        "tokens": {
            name: {key: counts.get(key, 0) for key in ("input_tokens", "output_tokens")}
            for name, counts in usage.usage_metadata.items()
        },
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({key: summary[key] for key in
                      ("ticket", "outcome", "seconds", "tokens", "files", "comments")}, indent=2))
    return 0 if outcome == "tests_ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
