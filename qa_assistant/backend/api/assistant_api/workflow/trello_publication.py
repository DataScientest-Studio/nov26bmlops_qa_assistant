"""The comment that carries written tests when the assistant itself cannot push them.

A person with write access publishes them with their own GitHub login (see
backend.adapters.trello.publish), so the assistant never needs a write credential.
"""

import re
from dataclasses import dataclass

FENCE = "````"  # four backticks: the generated code may contain three
HEADING = "QA Assistant publication"
LABELS = ("Pull request", "Branch", "Path", "Title")


@dataclass(frozen=True)
class Publication:
    pull_url: str
    branch: str
    path: str
    title: str
    body: str
    content: str


def render(headline: str, publication: Publication) -> str:
    return (
        f"{headline}\n\n{HEADING}\n"
        f"Pull request: {publication.pull_url}\nBranch: {publication.branch}\n"
        f"Path: {publication.path}\nTitle: {publication.title}\n\n"
        f"Pull request description:\n{FENCE}text\n{publication.body}\n{FENCE}\n\n"
        f"Test file:\n{FENCE}python\n{publication.content}\n{FENCE}"
    )


def parse(comment: str) -> Publication | None:
    """The publication in a card comment, or None when it is absent or was cut short."""
    start = comment.find(f"\n{HEADING}\n")
    if start < 0:
        return None
    text = comment[start:]
    fields = {}
    for label in LABELS:
        found = re.search(rf"^{label}: (.+)$", text, re.MULTILINE)
        if not found:
            return None
        fields[label] = found[1].strip()
    body = re.search(rf"{FENCE}text\n(.*?)\n{FENCE}\n", text, re.DOTALL)
    code = re.search(rf"{FENCE}python\n(.*)\n{FENCE}\s*$", text, re.DOTALL)
    if not body or not code:
        return None
    return Publication(fields["Pull request"], fields["Branch"], fields["Path"], fields["Title"],
                       body[1], code[1])


def instructions(ticket: str, branch: str, base: str) -> str:
    """What whoever picks the card up has to do, written for a team member who has never seen it."""
    command = f"uv run python -m backend.adapters.trello.publish {ticket}"
    return (
        "**How to open the pull request** (for anyone with write access to the repository; the "
        "assistant itself has none, on purpose)\n\n"
        "One-time setup:\n"
        "1. Install the GitHub CLI and log in with your own account: `gh auth login`.\n"
        "2. In the `qa_assistant` folder of the repository keep `.env` with the `TRELLO_*` values "
        "and run `uv sync --frozen`.\n\n"
        "Every time:\n"
        "1. Open a terminal in the `qa_assistant` folder.\n"
        f"2. Check the plan, nothing is pushed: `{command} --dry-run`\n"
        f"3. Publish: `{command}`\n\n"
        f"The command creates the branch `{branch}`, adds the test file from the comment below "
        f"and opens a pull request into `{base}` with your GitHub login. It reuses the branch or "
        "the open pull request if it already exists, so running it twice is safe. It then "
        "comments the pull request link on this card.\n\n"
        "After that: let the checks run, review the tests and merge the pull request yourself. "
        "The assistant has not run these tests and never merges anything."
    )
