"""Fakes shared by the Trello tests: HTTP session, board content and model steps."""

from backend.adapters.github.pulls import ChangedFile, PullRequest
from backend.adapters.trello.models import Attachment, Card
from backend.api.assistant_api.core.schemas import (
    CodeReview,
    GeneratedTest,
    GeneratedTests,
    LeftOutScenario,
    ReviewNote,
    Scenario,
    ScenarioSet,
)

LABELS = ("Reviewing", "TC_Gen_In_Progress", "TC_Gen_Completed", "Refinement_Completed",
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


def scenario(sid="S1", criterion="AC-107-1"):
    return Scenario(id=sid, criterion_id=criterion, title="Month 13 is refused", level="unit",
                    preconditions=["No network"], steps=["Call ingest with month 13"],
                    expected="ValueError before any download", basis=f"{criterion}")


class FakeReviewer:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def review(self, data):
        self.calls.append(data)
        if self.error:
            raise self.error
        return CodeReview(summary="The change adds a source key.",
                          notes=[ReviewNote(severity="info", criterion_id="AC-107-2",
                                            note="Second ingestion is skipped.")],
                          questions=[])


class FakeScenarios:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or ScenarioSet(scenarios=[scenario()], questions=[])

    def write(self, data):
        self.calls.append(data)
        return self.result


class FakeTests:
    def __init__(self, code=None, scenario_id="S1", criterion="AC-107-1", imports=("import pytest",),
                 none=False, left_out=()):
        self.calls = []
        self.code = code or (
            "def test_month_13_is_refused():\n"
            "    with pytest.raises(ValueError):\n"
            "        raise ValueError('Invalid month or row limit')\n")
        self.scenario_id, self.criterion, self.imports = scenario_id, criterion, list(imports)
        self.none, self.left_out = none, [LeftOutScenario(scenario_id=a, reason=b) for a, b in left_out]

    def write(self, data):
        self.calls.append(data)
        tests = [] if self.none else [
            GeneratedTest(scenario_id=self.scenario_id, criterion_id=self.criterion, code=self.code)]
        return GeneratedTests(imports=self.imports, tests=tests, left_out=self.left_out)


class FakeSpec:
    def __init__(self, passages=None, error=None):
        self.calls, self.error = [], error
        self._passages = passages if passages is not None else [
            {"source": "FUNCTIONAL_SPEC.md", "section": "3", "heading": "Ingestion",
             "text": "ingest in services/pipeline/flow.py raises ValueError('Invalid month or row limit')"}]

    def passages(self, criteria):
        self.calls.append(list(criteria))
        if self.error:
            raise self.error
        return self._passages
