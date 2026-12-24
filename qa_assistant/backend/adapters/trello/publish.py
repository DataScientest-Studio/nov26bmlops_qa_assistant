"""Open the pull request for tests the assistant wrote but could not push.

    uv run python -m backend.adapters.trello.publish TX-107 [--dry-run]

The assistant holds no GitHub write credential. When it cannot push, it leaves the test
file and the pull request text in a card comment. This command, run by a person, reads
that comment and opens the pull request with that person's own GitHub login (the GitHub
CLI, `gh auth login`). The login is used in this process only; it is never stored or shown.
"""

import argparse
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Protocol

# Importing the settings module loads the local .env file.
import backend.api.assistant_api.core.config  # noqa: F401
from backend.adapters.github.pulls import GitHubClient, GitHubError, PullRequests
from backend.adapters.trello.client import TrelloClient
from backend.adapters.trello.models import TrelloError
from backend.api.assistant_api.workflow.trello_publication import Publication, parse


class CardSource(Protocol):
    def find_card(self, reference: str) -> str: ...

    def comments(self, card_id: str) -> list[str]: ...

    def add_comment(self, card_id: str, text: str) -> None: ...


def gh_token() -> str:
    try:
        result = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitHubError(f"The GitHub CLI could not be run ({type(exc).__name__}); install gh and "
                          "run `gh auth login`") from exc
    token = result.stdout.strip()
    if result.returncode != 0 or not token:
        raise GitHubError("The GitHub CLI is not logged in; run `gh auth login`")
    return token


def latest_publication(comments: Sequence[str]) -> Publication | None:
    for text in comments:  # newest first
        found = parse(text)
        if found:
            return found
    return None


def publish_card(
    reference: str,
    *,
    trello: CardSource,
    github: Callable[[], PullRequests],
    dry_run: bool,
    out: Callable[[str], None] = print,
) -> int:
    card_id = trello.find_card(reference)
    publication = latest_publication(trello.comments(card_id))
    if publication is None:
        out("No unpublished tests were found in the comments of that card.")
        return 1
    client = github()
    pull = client.get(publication.pull_url)
    out(f"Pull request reviewed: {pull.url}\nNew branch: {publication.branch} "
        f"(from {pull.head_sha[:12]})\nFile: {publication.path}\n"
        f"New pull request into: {pull.head_ref}\nTitle: {publication.title}")
    if dry_run:
        out("Dry run: nothing was pushed.")
        return 0
    url = client.publish(pull, branch=publication.branch, files={publication.path: publication.content},
                         title=publication.title, body=publication.body)
    trello.add_comment(card_id, f"Pull request for the generated tests: {url}\nOpened by a person "
                                "with their own GitHub login; a person must review and merge it.")
    out(f"Pull request: {url}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("card", help="ticket id (TX-107), card short link or card id")
    parser.add_argument("--dry-run", action="store_true", help="show the plan without pushing")
    args = parser.parse_args(argv)
    key, token, board = (os.getenv(name, "").strip()
                         for name in ("TRELLO_API_KEY", "TRELLO_TOKEN", "TRELLO_BOARD_ID"))
    if not (key and token and board):
        print("TRELLO_API_KEY, TRELLO_TOKEN and TRELLO_BOARD_ID are required.", file=sys.stderr)
        return 2
    try:
        return publish_card(
            args.card, trello=TrelloClient(key, token, board),
            github=lambda: GitHubClient(gh_token()), dry_run=args.dry_run)
    except (TrelloError, GitHubError) as exc:
        print(f"Not published: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
