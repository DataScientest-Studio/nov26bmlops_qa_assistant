"""Fakes shared by the Trello tests: HTTP session, board content and pull request."""

from backend.adapters.github.pulls import ChangedFile, PullRequest
from backend.adapters.trello.models import Attachment, Card

LABELS = ("Reviewing", "TC_Gen_In_Progress", "TC_Gen_Completed", "TC_Gen_Error",
          "Refinement_Completed", "TC_Review_Completed",
          "Test_Gen_In_Progress", "Test_Gen_Completed", "Test_Gen_Error",
          "Review_Error", "blocked", "Answers_Provided")
PULL_URL = "https://github.com/acme/taxi/pull/7"
DESCRIPTION = (
    "### Story\n\nAs a data engineer, I want ingestion to be safe to retry.\n\n"
    "### Acceptance criteria\n\n"
    "- [ ] AC-107-1: An invalid month or a limit under 100 fails before anything is downloaded.\n"
    "- [ ] AC-107-2: Ingesting the same source twice does not duplicate rows.\n"
)


class FakeResponse:
    def __init__(self, status: int = 200, data=None):
        self.status_code = status
        self._data = data
        self.content = b"" if data is None else b"x"

    def json(self):
        return self._data


class FakeSession:
    """Answers (method, path) pairs from a table; anything unexpected fails the test."""

    def __init__(self, base: str, routes: dict):
        self.base, self.routes, self.calls = base, routes, []

    def request(self, method, url, **kwargs):
        path = url[len(self.base):]
        self.calls.append((method, path, kwargs))
        answer = self.routes.get((method, path))
        if answer is None:
            raise AssertionError(f"unexpected call {method} {path}")
        return answer(kwargs) if callable(answer) else answer


def card(labels=(), attachments=(Attachment("PR", PULL_URL),), desc=DESCRIPTION, list_name="Ready for test"):
    return Card(id="c1", name="TX-107: Ingestion", desc=desc, list_name=list_name,
                labels=tuple(labels), attachments=tuple(attachments), short_link="abc123")


def pull(head_repo="acme/taxi"):
    return PullRequest(
        owner="acme", repo="taxi", number=7, url=PULL_URL, title="Idempotent ingestion",
        body="Adds a source key", head_ref="feature/ingest", head_sha="a" * 40,
        head_repo=head_repo, base_repo="acme/taxi",
        files=(ChangedFile("services/pipeline/flow.py", "modified", "@@ -1 +1 @@\n+key = sha256"),))
