"""Start the ticket test workflow on GitHub Actions and read its result."""

import io
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from xml.etree import ElementTree

import requests
from backend.adapters.github.pulls import API, GitHubError

# From this version on, a workflow dispatch answers with the id of the run it created.
API_VERSION = "2026-03-10"
REPORT_ARTIFACT = "ticket-test-results"
REPORT_FILE = "test-results.xml"
MAX_REPORT_BYTES = 2_000_000
MAX_FAILED_NAMES = 20
GENERATED_BRANCH_PREFIX = "qa-assistant/"


@dataclass(frozen=True)
class RunRef:
    id: int
    url: str


@dataclass(frozen=True)
class Run:
    status: str
    conclusion: str | None
    url: str


@dataclass(frozen=True)
class RunReport:
    passed: int
    failed: int
    skipped: int
    failed_names: tuple[str, ...]


class WorkflowRuns(Protocol):
    def dispatch(self, repo: str, workflow: str, *, sha: str, request_id: str) -> RunRef: ...

    def find(self, repo: str, workflow: str, request_id: str) -> RunRef | None: ...

    def get(self, repo: str, run_id: int) -> Run: ...

    def report(self, repo: str, run_id: int) -> RunReport | None: ...

    def open_generated_pulls(self, repo: str, base_branch: str) -> Sequence[str]: ...


def parse_report(data: bytes) -> RunReport | None:
    """Read a JUnit file. It is written by the tested code, so it is never trusted."""
    if len(data) > MAX_REPORT_BYTES or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        return None
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return None
    passed = failed = skipped = 0
    names: list[str] = []
    for case in root.iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            failed += 1
            names.append(f"{case.get('classname', '')}::{case.get('name', '')}")
        elif case.find("skipped") is not None:
            skipped += 1
        else:
            passed += 1
    return RunReport(passed, failed, skipped, tuple(names[:MAX_FAILED_NAMES]))


class GitHubRuns:
    """Needs a token with Actions read and write and Pull requests read."""

    def __init__(
        self,
        token: str,
        *,
        session: requests.Session | None = None,
        base_url: str = API,
        timeout: float = 20.0,
    ) -> None:
        self._session = session or requests.Session()
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": API_VERSION,
        }

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        try:
            response = self._session.request(
                method,
                f"{self._base_url}{path}",
                headers=self._headers,
                timeout=self._timeout,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise GitHubError(f"GitHub request failed: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            hint = ""
            if response.status_code in (401, 403, 404):
                hint = " (check the Actions permission of GITHUB_TOKEN and that the workflow is on main)"
            raise GitHubError(f"GitHub answered {response.status_code} for {method} {path}{hint}")
        return response

    def dispatch(self, repo: str, workflow: str, *, sha: str, request_id: str) -> RunRef:
        data = self._request(
            "POST",
            f"/repos/{repo}/actions/workflows/{workflow}/dispatches",
            json={"ref": "main", "inputs": {"sha": sha, "request_id": request_id}},
        ).json()
        return RunRef(int(data["workflow_run_id"]), data["html_url"])

    def find(self, repo: str, workflow: str, request_id: str) -> RunRef | None:
        data = self._request(
            "GET",
            f"/repos/{repo}/actions/workflows/{workflow}/runs",
            params={"event": "workflow_dispatch", "per_page": 100},
        ).json()
        for run in data.get("workflow_runs", []):
            if run.get("display_title") == f"Ticket tests {request_id}":
                return RunRef(int(run["id"]), run["html_url"])
        return None

    def get(self, repo: str, run_id: int) -> Run:
        data = self._request("GET", f"/repos/{repo}/actions/runs/{run_id}").json()
        return Run(data["status"], data.get("conclusion"), data["html_url"])

    def report(self, repo: str, run_id: int) -> RunReport | None:
        listing = self._request(
            "GET", f"/repos/{repo}/actions/runs/{run_id}/artifacts",
            params={"name": REPORT_ARTIFACT},
        ).json()
        artifacts = listing.get("artifacts", [])
        if not artifacts or artifacts[0].get("size_in_bytes", 0) > MAX_REPORT_BYTES:
            return None
        # The answer redirects to a short-lived download URL on another host;
        # requests does not forward the Authorization header there.
        archive = self._request("GET", f"/repos/{repo}/actions/artifacts/{artifacts[0]['id']}/zip")
        try:
            with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
                if bundle.getinfo(REPORT_FILE).file_size > MAX_REPORT_BYTES:
                    return None
                return parse_report(bundle.read(REPORT_FILE))
        except (zipfile.BadZipFile, KeyError):
            return None

    def open_generated_pulls(self, repo: str, base_branch: str) -> Sequence[str]:
        rows = self._request(
            "GET", f"/repos/{repo}/pulls",
            params={"state": "open", "base": base_branch, "per_page": 100},
        ).json()
        return [
            row["html_url"] for row in rows
            if row["head"]["ref"].startswith(GENERATED_BRANCH_PREFIX)
        ]


class MemoryRuns:
    """Simulated Actions: the test decides how each run ends."""

    def __init__(self) -> None:
        self.dispatched: list[dict[str, str]] = []
        self.results: dict[int, tuple[Run, RunReport | None]] = {}
        self.pending_pulls: list[str] = []

    def _ref(self, run_id: int) -> RunRef:
        return RunRef(run_id, f"https://github.com/runs/{run_id}")

    def dispatch(self, repo: str, workflow: str, *, sha: str, request_id: str) -> RunRef:
        self.dispatched.append(
            {"repo": repo, "workflow": workflow, "sha": sha, "request_id": request_id}
        )
        return self._ref(len(self.dispatched))

    def find(self, repo: str, workflow: str, request_id: str) -> RunRef | None:
        for number, entry in enumerate(self.dispatched, start=1):
            if entry["request_id"] == request_id:
                return self._ref(number)
        return None

    def finish(self, run_id: int, conclusion: str, report: RunReport | None = None) -> None:
        self.results[run_id] = (Run("completed", conclusion, self._ref(run_id).url), report)

    def get(self, repo: str, run_id: int) -> Run:
        if run_id in self.results:
            return self.results[run_id][0]
        return Run("in_progress", None, self._ref(run_id).url)

    def report(self, repo: str, run_id: int) -> RunReport | None:
        return self.results[run_id][1]

    def open_generated_pulls(self, repo: str, base_branch: str) -> Sequence[str]:
        return list(self.pending_pulls)
