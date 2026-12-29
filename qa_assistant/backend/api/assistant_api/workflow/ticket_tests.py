"""Run the unit tests for a card moved to "Ready for test" and comment the result.

The run happens on GitHub Actions. This workflow only dispatches it, waits by asking
again later, and writes one comment on the card. It never executes the tested code.
"""

import fcntl
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from backend.adapters.github.pulls import GitHubError, PullRequests, parse_pull_url
from backend.adapters.github.runs import Run, RunReport, WorkflowRuns
from backend.adapters.trello.models import Board, BoardEvent, TrelloError
from backend.api.assistant_api.store.ticket_tests import TicketTestStore

logger = logging.getLogger("qa_assistant.ticket_tests")
RUN_DEADLINE = timedelta(minutes=60)
POLL_SECONDS = 15
NAME_LIMIT = 200


class TicketTestRunner:
    def __init__(
        self,
        *,
        store: TicketTestStore,
        board: Board,
        pulls: PullRequests,
        runs: WorkflowRuns,
        repository: str,
        workflow: str,
        lock_path: Path,
        in_progress: str = "In Progress",
        ready_for_test: str = "Ready for test",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.store = store
        self._board = board
        self._pulls = pulls
        self._runs = runs
        self._repository = repository
        self._workflow = workflow
        self.lock_path = lock_path
        self._in_progress = in_progress
        self._ready = ready_for_test
        self._clock = clock

    def relevant(self, event: BoardEvent) -> bool:
        return (
            event.kind == "card_moved"
            and event.list_before == self._in_progress
            and event.list_after == self._ready
        )

    def enqueue(self, event: BoardEvent) -> str:
        return self.store.enqueue(event)

    def recover(self) -> None:
        """Settle jobs stopped mid-call without starting a second run or comment."""
        for job in self.store.interrupted():
            action_id = job["action_id"]
            if job["state"] == "posting":
                self.store.update(action_id, "uncertain")
                logger.warning("Ticket test comment delivery uncertain action_id=%s", action_id)
                continue
            try:
                if not self._adopt_run(job):
                    self.store.update(action_id, "pending")
            except GitHubError as exc:  # try again on the next round
                logger.error("Ticket test recovery failed action_id=%s error_type=%s",
                             action_id, type(exc).__name__)

    def _adopt_run(self, job: dict[str, Any]) -> bool:
        """Continue with the run GitHub already has for this job, if there is one."""
        found = self._runs.find(job["repo"], self._workflow, job["action_id"])
        if found:
            self.store.update(job["action_id"], "running", run_id=found.id, run_url=found.url)
        return found is not None

    def run_once(self) -> None:
        """Advance every open job by one step."""
        for job in self.store.open_jobs():
            try:
                if job["state"] == "pending":
                    self._dispatch(job)
                elif job["state"] == "running":
                    self._check(job)
                else:
                    self._post(job)
            except (GitHubError, TrelloError) as exc:
                self._handle_error(job, exc)

    def _handle_error(self, job: dict[str, Any], exc: Exception) -> None:
        action_id = job["action_id"]
        logger.error(
            "Ticket test step failed action_id=%s state=%s error_type=%s",
            action_id, job["state"], type(exc).__name__,
        )
        current = self.store.get(action_id) or job
        if current["state"] == "dispatching":
            # The call may have reached GitHub although its answer was lost.
            try:
                if self._adopt_run(current):
                    return
            except GitHubError:
                pass
        if current["state"] == "posting":
            self.store.update(action_id, "uncertain", error_type=type(exc).__name__)
        elif current["state"] == "running" and not self._expired(current):
            # Waiting for a result survives a passing GitHub failure.
            self.store.update(action_id, "running", error_type=type(exc).__name__)
        else:
            self.store.update(
                action_id, "ready_comment", error_type=type(exc).__name__,
                comment=(
                    f"QA Assistant: the unit test result could not be read. {exc}\n\n"
                    f"Run: {current['run_url']}"
                    if current["state"] == "running"
                    else f"QA Assistant: the unit tests could not be run. {exc}"
                ),
            )

    def _refuse(self, action_id: str, reason: str) -> None:
        self.store.update(
            action_id, "ready_comment",
            comment=f"QA Assistant: the unit tests were not run. {reason}",
        )

    def _dispatch(self, job: dict[str, Any]) -> None:
        action_id = job["action_id"]
        card = self._board.card(job["card_id"])
        if card.list_name != self._ready:
            self.store.update(action_id, "done")
            return
        urls = [item.url for item in card.attachments if parse_pull_url(item.url)]
        if len(urls) != 1:
            self._refuse(action_id, "Attach exactly one GitHub pull request to the card.")
            return
        pull = self._pulls.get(urls[0])
        if pull.base_repo.lower() != self._repository.lower():
            self._refuse(action_id, f"Only pull requests of {self._repository} can be tested.")
            return
        if pull.head_repo != pull.base_repo:
            self._refuse(action_id, "Pull requests from forks are not run.")
            return
        # Recorded before the call, so a restart looks for the run before starting one.
        self.store.update(
            action_id, "dispatching", repo=self._repository, head_sha=pull.head_sha,
            head_ref=pull.head_ref, dispatched_at=self._clock().isoformat(),
        )
        run = self._runs.dispatch(
            self._repository, self._workflow, sha=pull.head_sha, request_id=action_id
        )
        self.store.update(action_id, "running", run_id=run.id, run_url=run.url)
        logger.info("Ticket tests started action_id=%s run_id=%s", action_id, run.id)

    def _expired(self, job: dict[str, Any]) -> bool:
        started = job.get("dispatched_at")
        return bool(started) and self._clock() - datetime.fromisoformat(started) > RUN_DEADLINE

    def _check(self, job: dict[str, Any]) -> None:
        action_id = job["action_id"]
        run = self._runs.get(job["repo"], job["run_id"])
        if run.status != "completed":
            if self._expired(job):
                self.store.update(
                    action_id, "ready_comment",
                    comment="QA Assistant: the unit test run did not finish in time.\n\n"
                            f"Run: {run.url}",
                )
            else:
                self.store.update(action_id, "running")
            return
        report = self._runs.report(job["repo"], job["run_id"])
        pending = self._runs.open_generated_pulls(job["repo"], job["head_ref"])
        self.store.update(
            action_id, "ready_comment", comment=render_result(run, report, job["head_sha"], pending)
        )

    def _post(self, job: dict[str, Any]) -> None:
        self.store.update(job["action_id"], "posting")
        self._board.add_comment(job["card_id"], job["comment"])
        self.store.update(job["action_id"], "done")


def _plain(name: str) -> str:
    """A test name comes from the tested code: keep it on one line and inert."""
    return " ".join(name.replace("`", "'").split())[:NAME_LIMIT]


def render_result(run: Run, report: RunReport | None, sha: str, pending_pulls) -> str:
    # The conclusion comes from GitHub; the counts come from a file the tested code wrote.
    headline = {
        "success": "unit tests passed",
        "failure": "unit tests failed",
        "cancelled": "the unit test run was cancelled",
        "timed_out": "the unit test run timed out",
    }.get(run.conclusion or "", f"the unit test run ended with '{run.conclusion}'")
    lines = [f"QA Assistant: {headline}.", "", f"Commit: {sha[:12]}"]
    if report is None:
        lines.append("No test report was produced; open the run to see which step failed.")
    else:
        lines.append(
            f"{report.passed} passed, {report.failed} failed, {report.skipped} skipped"
        )
        if report.failed_names:
            lines.extend(["", "Failed tests:"])
            lines.extend(f"- `{_plain(name)}`" for name in report.failed_names)
    lines.extend(["", f"Run: {run.url}"])
    if pending_pulls:
        lines.extend(["", "Not included, because these generated test PRs are not merged yet:"])
        lines.extend(f"- {url}" for url in pending_pulls)
    return "\n".join(lines)


class TicketTestWorker:
    def __init__(self, runner: TicketTestRunner):
        self._runner = runner
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="ticket-tests", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        self._runner.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self._runner.lock_path.open("a") as lock:
            while not self._stop.is_set():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self._stop.wait(2)
            while not self._stop.is_set():
                try:
                    # Only this thread works on the jobs, so any job found mid-call is stale.
                    self._runner.recover()
                    self._runner.run_once()
                except Exception as exc:  # one bad job must not stop the worker
                    logger.error("Ticket test worker failed error_type=%s", type(exc).__name__)
                self._stop.wait(POLL_SECONDS)
