"""The unit test run for a card moved to "Ready for test", with simulated adapters."""

import io
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from backend.adapters.github.pulls import GitHubError, MemoryPullRequests
from backend.adapters.github.runs import (
    API_VERSION,
    GitHubRuns,
    MemoryRuns,
    RunReport,
    parse_report,
)
from backend.adapters.trello.client import MemoryBoard
from backend.adapters.trello.models import Attachment, BoardEvent
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.ticket_tests import TicketTestStore
from backend.api.assistant_api.workflow.ticket_tests import TicketTestRunner
from trello_fixtures import LABELS, PULL_URL, FakeResponse, FakeSession, card, pull

JUNIT = b"""<testsuites><testsuite>
<testcase classname="tests.test_api" name="test_ok"/>
<testcase classname="tests.test_api" name="test_bad"><failure message="x"/></testcase>
<testcase classname="tests.test_e2e" name="test_platform"><skipped/></testcase>
</testsuite></testsuites>"""


def event(action_id="a1", before="In Progress", after="Ready for test"):
    return BoardEvent(action_id, "card_moved", "c1", "dev", list_before=before, list_after=after)


class Setup:
    def __init__(self, tmp_path, **card_options):
        self.now = datetime(2026, 12, 28, tzinfo=UTC)
        self.board = MemoryBoard(LABELS)
        self.board.add_card(card(**card_options))
        self.pulls = MemoryPullRequests()
        self.pulls.add(pull())
        self.runs = MemoryRuns()
        self.store = TicketTestStore(Database(tmp_path / "workflow.sqlite3"))
        self.runner = TicketTestRunner(
            store=self.store, board=self.board, pulls=self.pulls, runs=self.runs,
            repository="acme/taxi", workflow="ticket-tests.yml",
            lock_path=tmp_path / "lock", clock=lambda: self.now,
        )

    def state(self):
        return self.store.get("a1")["state"]

    def steps(self, count=1):
        for _ in range(count):
            self.runner.run_once()

    def comments(self):
        return [text for _, text in self.board.comments]


def test_only_the_move_from_in_progress_to_ready_for_test_is_relevant(tmp_path):
    runner = Setup(tmp_path).runner

    assert runner.relevant(event())
    assert not runner.relevant(event(before="To Do"))
    assert not runner.relevant(event(after="Done"))


def test_the_pull_head_is_tested_and_the_result_commented_once(tmp_path):
    setup = Setup(tmp_path)
    assert setup.runner.enqueue(event()) == "queued"
    setup.steps(2)
    assert setup.runs.dispatched == [{
        "repo": "acme/taxi", "workflow": "ticket-tests.yml", "sha": "a" * 40, "request_id": "a1"}]
    assert setup.comments() == []

    setup.runs.finish(1, "failure", RunReport(3, 1, 2, ("tests.test_api::test_bad",)))
    setup.steps(4)

    assert setup.state() == "done"
    [comment] = setup.comments()
    assert "unit tests failed" in comment
    assert "Commit: aaaaaaaaaaaa" in comment
    assert "3 passed, 1 failed, 2 skipped" in comment
    assert "`tests.test_api::test_bad`" in comment
    assert "https://github.com/runs/1" in comment


def test_a_repeated_webhook_starts_no_second_run(tmp_path):
    setup = Setup(tmp_path)
    setup.runner.enqueue(event())
    setup.steps()

    assert setup.runner.enqueue(event()) == "duplicate"
    setup.steps()

    assert len(setup.runs.dispatched) == 1


@pytest.mark.parametrize("conclusion, headline", [
    ("success", "unit tests passed"),
    ("cancelled", "run was cancelled"),
    ("failure", "unit tests failed"),
])
def test_a_missing_report_is_said_and_the_conclusion_kept(tmp_path, conclusion, headline):
    setup = Setup(tmp_path)
    setup.runner.enqueue(event())
    setup.steps()
    setup.runs.finish(1, conclusion)
    setup.steps(2)

    [comment] = setup.comments()
    assert headline in comment and "No test report was produced" in comment


def test_unmerged_generated_tests_are_named(tmp_path):
    setup = Setup(tmp_path)
    setup.runs.pending_pulls = ["https://github.com/acme/taxi/pull/9"]
    setup.runner.enqueue(event())
    setup.steps()
    setup.runs.finish(1, "success", RunReport(4, 0, 2, ()))
    setup.steps(2)

    assert "not merged yet:\n- https://github.com/acme/taxi/pull/9" in setup.comments()[0]


@pytest.mark.parametrize("attachments", [
    (),
    (Attachment("PR", PULL_URL), Attachment("PR", "https://github.com/acme/taxi/pull/8")),
])
def test_a_card_without_exactly_one_pull_is_explained(tmp_path, attachments):
    setup = Setup(tmp_path, attachments=attachments)
    setup.runner.enqueue(event())
    setup.steps(2)

    assert setup.runs.dispatched == []
    assert "Attach exactly one GitHub pull request" in setup.comments()[0]


@pytest.mark.parametrize("head_repo, repository, reason", [
    ("someone/taxi", "acme/taxi", "forks"),
    ("acme/taxi", "acme/other", "Only pull requests of acme/other"),
])
def test_forks_and_other_repositories_are_not_run(tmp_path, head_repo, repository, reason):
    setup = Setup(tmp_path)
    setup.pulls = MemoryPullRequests()
    setup.pulls.add(pull(head_repo=head_repo))
    setup.runner._pulls, setup.runner._repository = setup.pulls, repository
    setup.runner.enqueue(event())
    setup.steps(2)

    assert setup.runs.dispatched == []
    assert reason in setup.comments()[0]


def test_a_card_that_left_ready_for_test_is_dropped(tmp_path):
    setup = Setup(tmp_path, list_name="In Progress")
    setup.runner.enqueue(event())
    setup.steps()

    assert setup.state() == "done" and setup.runs.dispatched == [] and setup.comments() == []


def test_a_run_that_never_finishes_is_reported(tmp_path):
    setup = Setup(tmp_path)
    setup.runner.enqueue(event())
    setup.steps()
    setup.now += timedelta(minutes=61)
    setup.steps(2)

    assert "did not finish in time" in setup.comments()[0]


def test_a_refused_dispatch_is_explained(tmp_path):
    setup = Setup(tmp_path)

    def refuse(*args, **kwargs):
        raise GitHubError("GitHub answered 403")

    setup.runs.dispatch = refuse
    setup.runner.enqueue(event())
    setup.steps(2)

    assert "could not be run. GitHub answered 403" in setup.comments()[0]


@pytest.mark.parametrize("run_exists, expected", [(True, "running"), (False, "pending")])
def test_a_restart_during_dispatch_looks_for_the_run_first(tmp_path, run_exists, expected):
    setup = Setup(tmp_path)
    setup.runner.enqueue(event())
    setup.store.update("a1", "dispatching", repo="acme/taxi", head_sha="a" * 40)
    if run_exists:
        setup.runs.dispatch("acme/taxi", "ticket-tests.yml", sha="a" * 40, request_id="a1")

    setup.runner.recover()

    assert setup.state() == expected


def test_a_restart_during_the_comment_does_not_post_again(tmp_path):
    setup = Setup(tmp_path)
    setup.runner.enqueue(event())
    setup.store.update("a1", "posting", comment="result")

    setup.runner.recover()
    setup.steps()

    assert setup.state() == "uncertain" and setup.comments() == []


def test_a_lost_dispatch_answer_adopts_the_run_instead_of_reporting_failure(tmp_path):
    setup = Setup(tmp_path)
    dispatch = setup.runs.dispatch

    def lose_answer(*args, **kwargs):
        dispatch(*args, **kwargs)
        raise GitHubError("GitHub request failed: Timeout")

    setup.runs.dispatch = lose_answer
    setup.runner.enqueue(event())
    setup.steps()

    assert setup.state() == "running" and len(setup.runs.dispatched) == 1


def test_a_result_that_stays_unreadable_is_reported_after_the_deadline(tmp_path):
    setup = Setup(tmp_path)
    setup.runner.enqueue(event())
    setup.steps()

    def fail(*args):
        raise GitHubError("GitHub answered 502")

    setup.runs.get = fail
    setup.steps()
    assert setup.state() == "running"
    setup.now += timedelta(minutes=61)
    setup.steps(2)

    assert "result could not be read" in setup.comments()[0]


def test_the_report_is_counted_and_unsafe_xml_refused():
    assert parse_report(JUNIT) == RunReport(1, 1, 1, ("tests.test_api::test_bad",))
    assert parse_report(b'<!DOCTYPE x [<!ENTITY a "b">]><x/>') is None
    assert parse_report(b"not xml") is None


def test_the_live_adapter_dispatches_on_main_and_reads_the_report():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("test-results.xml", JUNIT)
    download = FakeResponse(200, {})
    download.content = archive.getvalue()
    session = FakeSession("https://api.github.com", {
        ("POST", "/repos/acme/taxi/actions/workflows/ticket-tests.yml/dispatches"):
            FakeResponse(200, {"workflow_run_id": 5, "html_url": "https://github.com/r/5"}),
        ("GET", "/repos/acme/taxi/actions/runs/5/artifacts"):
            FakeResponse(200, {"artifacts": [{"id": 9, "size_in_bytes": 100}]}),
        ("GET", "/repos/acme/taxi/actions/artifacts/9/zip"): download,
    })
    runs = GitHubRuns("token", session=session)

    ref = runs.dispatch("acme/taxi", "ticket-tests.yml", sha="abc", request_id="a1")
    report = runs.report("acme/taxi", ref.id)

    assert ref.id == 5 and report.failed == 1
    _, _, sent = session.calls[0]
    assert sent["json"] == {"ref": "main", "inputs": {"sha": "abc", "request_id": "a1"}}
    assert sent["headers"]["X-GitHub-Api-Version"] == API_VERSION


def test_the_repository_setting_needs_the_trigger_and_a_token():
    with pytest.raises(ValueError, match="TICKET_TEST_REPOSITORY requires"):
        Settings(chat_model="test-model", ticket_test_repository="acme/taxi")
