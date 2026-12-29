"""Read a pull request and publish generated tests to a branch with a pull request."""

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

import requests

API = "https://api.github.com"
PULL_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)(?:[/?#].*)?$")
MAX_FILE_PAGES = 3


class GitHubError(Exception):
    pass


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str
    patch: str


@dataclass(frozen=True)
class PullRequest:
    owner: str
    repo: str
    number: int
    url: str
    title: str
    body: str
    head_ref: str
    head_sha: str
    head_repo: str
    base_repo: str
    files: tuple[ChangedFile, ...]


class PullRequests(Protocol):
    @property
    def can_write(self) -> bool: ...

    def get(self, url: str) -> PullRequest: ...

    def read_file(self, pull: PullRequest, path: str) -> str | None: ...

    def publish(
        self, pull: PullRequest, *, branch: str, files: Mapping[str, str], title: str, body: str
    ) -> str: ...


def parse_pull_url(url: str) -> tuple[str, str, int] | None:
    match = PULL_URL.match(url.strip())
    return (match[1], match[2], int(match[3])) if match else None


class GitHubClient:
    def __init__(
        self,
        token: str | None,
        *,
        session: requests.Session | None = None,
        base_url: str = API,
        timeout: float = 20.0,
    ) -> None:
        self._session = session or requests.Session()
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._can_write = bool(token)
        # Without a token only public repositories can be read, and nothing can be written.
        self._headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            self._headers["Authorization"] = f"Bearer {token}"

    @property
    def can_write(self) -> bool:
        return self._can_write

    def _call(self, method: str, path: str, *, allow_missing: bool = False, **kwargs: Any) -> Any:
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
        if response.status_code == 404 and allow_missing:
            return None
        if response.status_code >= 400:
            hint = ""
            if response.status_code in (401, 403, 404) and not self._can_write:
                hint = " (GITHUB_TOKEN is not set; only public repositories can be read)"
            elif response.status_code in (401, 403, 404):
                hint = (" (GITHUB_TOKEN must be allowed on this repository with Contents and "
                        "Pull requests set to read and write; for an organization the token "
                        "may also need its approval)" if method != "GET" else
                        " (check that GITHUB_TOKEN may access this repository)")
            raise GitHubError(f"GitHub answered {response.status_code} for {method} {path}{hint}")
        return response.json() if response.content else None

    def get(self, url: str) -> PullRequest:
        parsed = parse_pull_url(url)
        if parsed is None:
            raise GitHubError("Not a GitHub pull request URL")
        owner, repo, number = parsed
        base = f"/repos/{owner}/{repo}/pulls/{number}"
        data = self._call("GET", base)
        files: list[ChangedFile] = []
        for page in range(1, MAX_FILE_PAGES + 1):
            rows = self._call("GET", f"{base}/files", params={"per_page": 100, "page": page})
            files += [
                ChangedFile(row["filename"], row.get("status", ""), row.get("patch") or "")
                for row in rows
            ]
            if len(rows) < 100:
                break
        return PullRequest(
            owner=owner,
            repo=repo,
            number=number,
            url=data["html_url"],
            title=data.get("title") or "",
            body=data.get("body") or "",
            head_ref=data["head"]["ref"],
            head_sha=data["head"]["sha"],
            head_repo=(data["head"].get("repo") or {}).get("full_name", ""),
            base_repo=data["base"]["repo"]["full_name"],
            files=tuple(files),
        )

    def read_file(self, pull: PullRequest, path: str) -> str | None:
        row = self._call(
            "GET",
            f"/repos/{pull.owner}/{pull.repo}/contents/{quote(path)}",
            allow_missing=True,
            params={"ref": pull.head_sha},
        )
        if not row or row.get("encoding") != "base64":
            return None
        return base64.b64decode(row["content"]).decode("utf-8", errors="replace")

    def publish(
        self, pull: PullRequest, *, branch: str, files: Mapping[str, str], title: str, body: str
    ) -> str:
        """Put the files on an assistant-owned branch and open one pull request for them.

        The pull request targets the branch of the reviewed pull request, so the author sees
        the tests as a separate, reviewable change. An open pull request is left as it is, and a
        file already changed on the branch is never written over; a repeated call after a crash
        only finishes what is missing.
        """
        if not self._can_write:
            raise GitHubError("GITHUB_TOKEN is not set, so the tests cannot be pushed")
        if pull.head_repo != pull.base_repo:
            raise GitHubError("The pull request comes from a fork; tests cannot be pushed to it")
        repo = f"/repos/{pull.owner}/{pull.repo}"
        existing = self._call(
            "GET", f"{repo}/pulls", params={"head": f"{pull.owner}:{branch}", "state": "open"}
        )
        if existing:
            return existing[0]["html_url"]
        ref = self._call("GET", f"{repo}/git/ref/heads/{quote(branch)}", allow_missing=True)
        if ref is None:
            self._call(
                "POST", f"{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": pull.head_sha}
            )
        for path, content in files.items():
            current = self._call(
                "GET", f"{repo}/contents/{quote(path)}", allow_missing=True, params={"ref": branch}
            )
            payload: dict[str, Any] = {
                "message": f"test: add generated tests in {path}",
                "content": base64.b64encode(content.encode()).decode(),
                "branch": branch,
            }
            if current and current.get("sha"):
                original = self._call(
                    "GET", f"{repo}/contents/{quote(path)}", allow_missing=True,
                    params={"ref": pull.head_sha},
                )
                if not original or original.get("sha") != current["sha"]:
                    continue
                payload["sha"] = current["sha"]
            self._call("PUT", f"{repo}/contents/{quote(path)}", json=payload)
        created = self._call(
            "POST",
            f"{repo}/pulls",
            json={"title": title, "head": branch, "base": pull.head_ref, "body": body},
        )
        return created["html_url"]


class MemoryPullRequests:
    """Simulated GitHub: pull requests are registered by the test, publishing is recorded."""

    def __init__(self, *, can_write: bool = True) -> None:
        self.can_write = can_write
        self._pulls: dict[str, PullRequest] = {}
        self._files: dict[str, str] = {}
        self.published: list[dict[str, Any]] = []

    def add(self, pull: PullRequest, files: Mapping[str, str] | None = None) -> None:
        self._pulls[pull.url] = pull
        self._files.update(files or {})

    def get(self, url: str) -> PullRequest:
        parsed = parse_pull_url(url)
        if parsed is None:
            raise GitHubError("Not a GitHub pull request URL")
        for pull in self._pulls.values():
            if (pull.owner, pull.repo, pull.number) == parsed:
                return pull
        raise GitHubError("Unknown pull request")

    def read_file(self, pull: PullRequest, path: str) -> str | None:
        return self._files.get(path)

    def publish(
        self, pull: PullRequest, *, branch: str, files: Mapping[str, str], title: str, body: str
    ) -> str:
        if pull.head_repo != pull.base_repo:
            raise GitHubError("The pull request comes from a fork; tests cannot be pushed to it")
        for entry in self.published:
            if entry["branch"] == branch:
                return entry["url"]
        url = f"https://github.com/{pull.owner}/{pull.repo}/pull/{9000 + len(self.published)}"
        self.published.append(
            {"branch": branch, "base": pull.head_ref, "files": dict(files), "title": title,
             "body": body, "url": url}
        )
        return url
