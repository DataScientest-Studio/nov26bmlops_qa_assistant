"""Trello trigger: a card moved to "Ready for test" is reviewed and gets test scenarios;
the label Human_Approved starts test writing and opens a pull request.

Labels show the stage of the card. This code never merges anything: tests reach the
repository only through a pull request that a person reviews.
"""

import ast
import builtins
import hashlib
import logging
import re
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Protocol

from backend.adapters.github.pulls import GitHubError, PullRequest, PullRequests, parse_pull_url
from backend.adapters.trello.models import Board, BoardEvent, Card, TrelloError
from backend.api.assistant_api.core.schemas import (
    CodeReview,
    GeneratedTests,
    Scenario,
    ScenarioSet,
)
from backend.api.assistant_api.rag.models import ChunkKind, Retriever
from backend.api.assistant_api.store.trello import TrelloActionStore
from backend.api.assistant_api.workflow.trello_publication import Publication, instructions, render

logger = logging.getLogger("qa_assistant.trello")

REVIEWING = "Reviewing"
SCENARIOS_GENERATING = "Test_Cases_Generating"
SCENARIOS_GENERATED = "Test_Cases_Generated"
APPROVED = "Human_Approved"
TESTS_GENERATING = "Test_Generating"
TESTS_GENERATED = "Test_Generated"
REVIEW_ERROR = "Review_Error"
BLOCKED = "blocked"

RUNNING = (REVIEWING, SCENARIOS_GENERATING, TESTS_GENERATING)
STAGE_LABELS = (REVIEWING, SCENARIOS_GENERATING, SCENARIOS_GENERATED, TESTS_GENERATING,
                TESTS_GENERATED, REVIEW_ERROR, BLOCKED)

SECTION_TITLE = "## QA Assistant: test scenarios"
DESCRIPTION_LIMIT = 16000  # Trello accepts 16384 characters
PATCH_LIMIT = 6000
DIFF_LIMIT = 15000  # the gateway's injection filter scans every character, slowly
CONFTEST_LIMIT = 4000
TEST_DIFF_LIMIT = 4000  # the test step gets the code under test itself, so less diff
SOURCE_TOTAL_LIMIT = 7000
SOURCE_FILE_LIMIT = 4000
SOURCE_FILES = 3
SPEC_PASSAGE_LIMIT = 800
SPEC_TOTAL_LIMIT = 2500
SPEC_PASSAGES_PER_CRITERION = 2
MAX_CRITERIA = 6
COMMENT_LIMIT = 15000  # Trello accepts 16384 characters
MESSAGE_LIMIT = 1500
CRITERION_LINE = re.compile(r"^.*\bAC-\d+-\d+\b.*$", re.MULTILINE)
PYTHON_PATH = re.compile(r"[\w][\w./-]*\.py\b")
TICKET_ID = re.compile(r"\bTX-\d+\b")
SCENARIO_HEADING = re.compile(r"^###\s+(S\d+)\b", re.MULTILINE)
FORBIDDEN_NAMES = {"skip", "skipif", "xfail", "eval", "exec", "__import__", "system", "Popen",
                   "subprocess", "socket", "urlopen"}


class CodeReviewer(Protocol):
    def review(self, data: dict) -> CodeReview: ...


class ScenarioWriter(Protocol):
    def write(self, data: dict) -> ScenarioSet: ...


class TestCodeWriter(Protocol):
    def write(self, data: dict) -> GeneratedTests: ...


class SpecSource(Protocol):
    def passages(self, criteria: Sequence[str]) -> list[dict]: ...


class WorkflowError(Exception):
    """A problem a person can fix; the message is shown on the card."""


def split_section(description: str) -> tuple[str, str | None]:
    """The card text before the assistant's section, and the section itself (or None)."""
    index = description.find(SECTION_TITLE)
    if index < 0:
        return description.rstrip(), None
    return description[:index].rstrip(), description[index:].strip()


def render_section(review: CodeReview, scenarios: ScenarioSet, pull: PullRequest) -> str:
    lines = [SECTION_TITLE, "",
             f"Reviewed pull request: {pull.url} at commit `{pull.head_sha[:12]}`.",
             "Edit anything below if needed, then add the label **Human_Approved** to start "
             "writing the tests.", "", "### Review of the pull request", "", review.summary, ""]
    for note in review.notes:
        target = note.criterion_id or "change"
        lines.append(f"- [{note.severity}] {target}: {note.note}")
    lines += ["", "### Scenarios", ""]
    for item in scenarios.scenarios:
        lines += [f"### {item.id} {item.title}", "",
                  f"- Criterion: {item.criterion_id}", f"- Level: {item.level}",
                  f"- Basis: {item.basis}", "- Preconditions:"]
        lines += [f"  - {entry}" for entry in item.preconditions] or ["  - none"]
        lines += ["- Steps:"] + [f"  {number}. {step}" for number, step in enumerate(item.steps, 1)]
        lines += [f"- Expected: {item.expected}", ""]
    questions = [*review.questions, *scenarios.questions]
    if questions:
        lines += ["### Open questions (no scenario was written for these)", ""]
        lines += [f"- {question}" for question in dict.fromkeys(questions)]
    text = "\n".join(lines).rstrip()
    return text


def fit(base: str, section: str) -> str:
    """Join the original text and the section within Trello's description limit."""
    room = DESCRIPTION_LIMIT - len(base) - 2
    if len(section) > room:
        section = section[: max(room - 40, 0)].rstrip() + "\n\n(truncated: description limit)"
    return f"{base}\n\n{section}" if base else section


def redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def pull_payload(pull: PullRequest, limit: int = DIFF_LIMIT) -> dict:
    files, used = [], 0
    for item in pull.files:
        patch = item.patch[:PATCH_LIMIT]
        room = max(limit - used, 0)
        patch = patch[:room]
        used += len(patch)
        files.append({"path": item.path, "status": item.status, "patch": patch,
                      "truncated": len(patch) < len(item.patch)})
    return {"title": pull.title, "description": pull.body[:2000], "head_sha": pull.head_sha,
            "files": files}


def validate_scenarios(card_text: str, result: ScenarioSet) -> list[Scenario]:
    """Keep scenarios that verify a criterion the card really has; ids must be unique."""
    seen, kept = set(), []
    for item in result.scenarios:
        if item.id in seen or item.criterion_id not in card_text:
            continue
        seen.add(item.id)
        kept.append(item)
    return kept


class RetrieverSpecSource:
    """Specification passages for the criteria of a card, through the project's retriever."""

    def __init__(self, retriever: Retriever | None) -> None:
        self._retriever = retriever

    def passages(self, criteria: Sequence[str]) -> list[dict]:
        if self._retriever is None:
            return []
        found: dict[str, dict] = {}
        used = 0
        for criterion in criteria[:MAX_CRITERIA]:
            try:
                hits = self._retriever.search(
                    criterion, k=SPEC_PASSAGES_PER_CRITERION, kind=ChunkKind.SPEC)
            except Exception as exc:  # retrieval is a help here, not a requirement
                logger.warning("Specification search failed: %s", type(exc).__name__)
                return list(found.values())
            for hit in hits:
                chunk = hit.chunk
                room = min(SPEC_PASSAGE_LIMIT, SPEC_TOTAL_LIMIT - used)
                if chunk.key in found or room <= 0:
                    continue
                text = chunk.text[:room]
                used += len(text)
                found[chunk.key] = {"source": chunk.source, "section": chunk.section,
                                    "heading": chunk.heading, "text": text}
        return list(found.values())


def criterion_lines(text: str) -> list[str]:
    return [line.strip()[:300] for line in CRITERION_LINE.findall(text)][:MAX_CRITERIA]


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    return "tests" in parts[:-1] or parts[-1].startswith("test_") or parts[-1] == "conftest.py"


def source_paths(passages: Sequence[dict], pull: PullRequest) -> list[str]:
    """Files the specification names first, then the non-test Python files the change touches."""
    named = [path for passage in passages for path in PYTHON_PATH.findall(passage.get("text", ""))]
    changed = [item.path for item in pull.files if item.status != "removed"]
    ordered = [path for path in dict.fromkeys([*named, *changed])
               if path.endswith(".py") and not _is_test_path(path)]
    return ordered[:SOURCE_FILES * 2]


def excerpt(source: str, limit: int, hints: str) -> str:
    """The file when it fits; otherwise signatures, with the bodies of functions named in `hints`."""
    if len(source) <= limit:
        return source
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source[:limit]
    lines = source.splitlines()
    parts = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        end = node.end_lineno or node.lineno
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        if node.name in hints:
            parts.append("\n".join(lines[start - 1:end]))
        else:
            doc = (ast.get_docstring(node) or "").splitlines()[:1]
            parts.append("\n".join(lines[start - 1:node.lineno])
                         + (f'\n    """{doc[0]}"""' if doc else "") + "\n    ...")
    return "\n\n".join(parts)[:limit]


def _names(tree: ast.AST) -> set[str]:
    """Every identifier, attribute and imported module a piece of code refers to."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.add((node.module or "").split(".")[0])
            found.update(alias.name for alias in node.names)
    return found


def _bound_names(tree: ast.AST) -> set[str]:
    """Names a piece of code creates: imports, definitions, parameters, assignments."""
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            bound.add(node.id)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            bound.update((a.asname or a.name).split(".")[0] for a in node.names)
    return bound


def unresolved_names(generated: GeneratedTests) -> dict[str, list[str]]:
    """Per scenario, the names its test uses that nothing imports or defines.

    Models copy helper names from the diff they were shown; such a test fails with a
    NameError, so it is caught before anything is published. Fixtures are parameters here.
    """
    trees = {}
    for item in generated.tests:
        try:
            trees[item.scenario_id] = ast.parse(item.code)
        except SyntaxError:
            continue  # reported by validate_tests
    bound = set(dir(builtins))
    for line in generated.imports:
        try:
            bound |= _bound_names(ast.parse(line))
        except SyntaxError:
            continue
    for tree in trees.values():
        bound |= _bound_names(tree)
    missing = {}
    for sid, tree in trees.items():
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        if used - bound:
            missing[sid] = sorted(used - bound)
    return missing


def _parse(code: str, what: str) -> ast.Module:
    try:
        return ast.parse(code)
    except SyntaxError as exc:
        raise WorkflowError(f"{what} is not valid Python: {exc.msg}") from exc


def validate_tests(
    generated: GeneratedTests, section: str, card_text: str
) -> tuple[list[tuple[str, str, str]], list[str], list[tuple[str, str]]]:
    """Check generated code before it is written anywhere.

    Returns the accepted tests as (scenario, criterion, code), the import lines and the
    scenarios that got no test with the reason the model gave for each.
    """
    approved = set(SCENARIO_HEADING.findall(section))
    imports = []
    for line in generated.imports:
        tree = _parse(line, "A generated import")
        if not tree.body or not all(isinstance(n, ast.Import | ast.ImportFrom) for n in tree.body):
            raise WorkflowError("The generated imports contain something other than imports")
        if bad := _names(tree) & FORBIDDEN_NAMES:
            raise WorkflowError(f"A generated import uses {sorted(bad)[0]!r}, which is not allowed")
        imports.append(line.strip())
    accepted = []
    unresolved = unresolved_names(generated)
    for item in generated.tests:
        if item.scenario_id in unresolved and item.scenario_id in approved:
            continue  # reported below as left out
        if item.scenario_id not in approved or item.criterion_id not in card_text:
            raise WorkflowError(
                f"A generated test names {item.scenario_id}/{item.criterion_id}, which the "
                "approved scenarios do not contain"
            )
        tree = _parse(item.code, f"The test for {item.scenario_id}")
        if not any(isinstance(n, ast.FunctionDef) and n.name.startswith("test_") for n in tree.body):
            raise WorkflowError(f"The code for {item.scenario_id} defines no test_ function")
        if bad := _names(tree) & FORBIDDEN_NAMES:
            raise WorkflowError(
                f"The test for {item.scenario_id} uses {sorted(bad)[0]!r}, which is not allowed"
            )
        accepted.append((item.scenario_id, item.criterion_id, item.code.strip()))
    done = {scenario for scenario, _, _ in accepted}
    reasons = {item.scenario_id: item.reason.strip() for item in generated.left_out}
    for sid, names in unresolved.items():
        reasons[sid] = f"its test uses names that are not imported or defined: {', '.join(names)}"
    left_out = [(sid, reasons.get(sid, "the model gave no reason"))
                for sid in dict.fromkeys(SCENARIO_HEADING.findall(section)) if sid not in done]
    if not accepted:
        detail = "; ".join(f"{sid}: {reason}" for sid, reason in left_out)
        raise WorkflowError(f"No test could be written from the approved scenarios. {detail}")
    return accepted, imports, left_out


def render_test_file(ticket: str, version: str, tests: list[tuple[str, str, str]], imports: list[str]) -> str:
    """Every generated test starts with the marker and a line that traces it to its ticket."""
    out = ["# aigen: tests generated from approved scenarios; review before merging", ""]
    out += list(dict.fromkeys(imports)) + [""]
    for scenario, criterion, code in tests:
        out += ["", "# aigen", f"# ticket: {ticket} criterion: {criterion} case: {scenario} report: {version}",
                code, ""]
    return "\n".join(out).rstrip() + "\n"


class TrelloAutomation:
    def __init__(
        self,
        *,
        board: Board,
        pulls: PullRequests,
        reviewer: CodeReviewer,
        scenario_writer: ScenarioWriter,
        test_writer: TestCodeWriter,
        actions: TrelloActionStore,
        spec: SpecSource | None = None,
        in_progress: str = "In Progress",
        ready_for_test: str = "Ready for test",
        test_dir: str = "tests",
        secrets: Sequence[str] = (),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._board, self._pulls = board, pulls
        self._reviewer, self._scenarios, self._tests = reviewer, scenario_writer, test_writer
        self._actions = actions
        self._spec = spec
        self._in_progress, self._ready = in_progress, ready_for_test
        self._test_dir = test_dir.strip("/") or "tests"
        self._secrets = tuple(secrets)
        self._clock = clock
        self._lock = threading.Lock()  # one card change at a time; the store survives restarts

    def relevant(self, event: BoardEvent) -> bool:
        if event.kind == "card_moved":
            return event.list_before == self._in_progress and event.list_after == self._ready
        return event.kind == "label_added" and event.label == APPROVED

    def handle(self, event: BoardEvent) -> str:
        if not self.relevant(event):
            return "ignored"
        if not self._actions.claim(event.action_id, event.card_id, event.kind, self._clock()):
            logger.info("Trello automation duplicate action_id=%s card_id=%s", event.action_id, event.card_id)
            return "duplicate"
        logger.info("Trello automation started action_id=%s card_id=%s kind=%s",
                    event.action_id, event.card_id, event.kind)
        with self._lock:
            try:
                outcome = (self._review(event.card_id) if event.kind == "card_moved"
                           else self._write_tests(event.card_id, event.member))
                self._actions.finish(event.action_id, "done", outcome)
                logger.info("Trello automation completed action_id=%s card_id=%s outcome=%s",
                            event.action_id, event.card_id, outcome)
                return outcome
            except Exception as exc:  # report on the card; never leave the card half-labelled
                message = redact(self._explain(exc), self._secrets)[:MESSAGE_LIMIT]
                logger.error("Trello action %s failed: %s", event.action_id, message)
                self._fail(event, message)
                return "failed"

    @staticmethod
    def _explain(exc: Exception) -> str:
        """The text shown on the card: our own messages as they are, others by their kind."""
        if isinstance(exc, WorkflowError | TrelloError | GitHubError):
            return str(exc)
        if type(exc).__name__ == "StructuredOutputValidationError":
            return ("The model answered twice in a format that could not be read. Add the "
                    "label again to retry; if it keeps happening, shorten the scenarios")
        if "prompt injection" in str(exc).lower():
            return ("The model gateway rejected the request as a possible prompt injection. Its "
                    "filter matches wording loosely, so ordinary text in the card or the pull "
                    "request can trigger it; ask a maintainer to check the gateway filter")
        return f"{type(exc).__name__} while processing the card"

    def _fail(self, event: BoardEvent, message: str) -> None:
        testing = event.kind == "label_added"
        try:
            add, remove = (REVIEW_ERROR,), (*RUNNING, *((APPROVED,) if testing else ()))
            retry = (f"Fix the cause, then add {APPROVED} again to retry the test step, or move "
                     f"the card to {self._ready} again to start over." if testing else
                     f"Fix the cause, then move the card to {self._ready} again.")
            if testing and self._has_scenarios(event.card_id):
                add = (SCENARIOS_GENERATED, REVIEW_ERROR)  # the approved scenarios are still there
            self._board.update_labels(event.card_id, add=add, remove=remove)
            self._board.add_comment(
                event.card_id, f"The assistant could not finish: {message}\n\n{retry}")
        except Exception as exc:  # the board itself is unreachable
            logger.error("Could not report the failure on the card: %s", type(exc).__name__)
        self._actions.finish(event.action_id, "failed", message)

    @staticmethod
    def _no_source_message(pull: PullRequest) -> str:
        changed = ", ".join(item.path for item in pull.files[:6]) or "no files"
        return (f"No Python source of the code under test could be read from {pull.url} at "
                f"`{pull.head_sha[:12]}` (it changes: {changed}), so there is nothing to write "
                "tests against. Attach the pull request that implements this ticket and move the "
                "card to the review list again")

    def _has_scenarios(self, card_id: str) -> bool:
        _, section = split_section(self._board.card(card_id).desc)
        return bool(section and SCENARIO_HEADING.search(section))

    def _specification(self, card_text: str) -> list[dict]:
        if self._spec is None:
            return []
        try:
            return self._spec.passages(criterion_lines(card_text))
        except Exception as exc:
            logger.warning("Specification lookup failed: %s", type(exc).__name__)
            return []

    def _source_files(self, pull: PullRequest, passages: Sequence[dict], hints: str) -> list[dict]:
        files, used = [], 0
        for path in source_paths(passages, pull):
            if len(files) >= SOURCE_FILES or used >= SOURCE_TOTAL_LIMIT:
                break
            try:
                source = self._pulls.read_file(pull, path)
            except GitHubError as exc:
                logger.warning("Could not read %s: %s", path, exc)
                continue
            if not source:
                continue
            text = excerpt(source, min(SOURCE_FILE_LIMIT, SOURCE_TOTAL_LIMIT - used), hints)
            used += len(text)
            files.append({"path": path, "at_commit": pull.head_sha[:12],
                          "shortened": len(text) < len(source), "content": text})
        return files

    def _pull_for(self, card: Card) -> PullRequest:
        for attachment in card.attachments:
            if parse_pull_url(attachment.url):
                return self._pulls.get(attachment.url)
        links = [item.url for item in card.attachments if "github.com/" in item.url]
        if links:
            raise WorkflowError(
                "The card has GitHub links, but none is a pull request page "
                "(https://github.com/<owner>/<repo>/pull/<number>); attach the pull request itself"
            )
        raise WorkflowError("No GitHub pull request is attached to this card; attach it first")

    def _review(self, card_id: str) -> str:
        card = self._board.card(card_id)
        if any(label in card.labels for label in RUNNING):
            return "already_running"
        self._board.update_labels(card_id, add=(REVIEWING,), remove=(
            *(label for label in STAGE_LABELS if label != REVIEWING), APPROVED))
        logger.info("Trello PR review started card_id=%s", card_id)
        pull = self._pull_for(card)
        base, _ = split_section(card.desc)
        context = {"card": {"title": card.name, "description": base}, "pull_request": pull_payload(pull)}
        review = self._reviewer.review(context)
        context["specification"] = self._specification(f"{card.name}\n{base}")
        self._board.update_labels(card_id, add=(SCENARIOS_GENERATING,), remove=(REVIEWING,))
        logger.info("Trello scenario generation started card_id=%s", card_id)
        result = self._scenarios.write({**context, "code_review": review.model_dump()})
        scenarios = validate_scenarios(f"{card.name}\n{base}", result)
        self._board.set_description(
            card_id, fit(base, render_section(review, ScenarioSet(scenarios=scenarios,
                                                                   questions=result.questions), pull)))
        if not scenarios:
            self._board.update_labels(card_id, add=(BLOCKED,), remove=(SCENARIOS_GENERATING,))
            self._board.add_comment(
                card_id, "No test scenario could be written because the criteria leave the expected "
                "result open. The questions are in the description; answer them, then move the card "
                f"to {self._ready} again.")
            return "blocked"
        self._board.update_labels(card_id, add=(SCENARIOS_GENERATED,), remove=(SCENARIOS_GENERATING,))
        warning = ""
        if not source_paths(context["specification"], pull):
            warning = ("\n\nWarning: this pull request changes no Python source file, so tests "
                       "cannot be written from it. Check that the right pull request is attached.")
        self._board.add_comment(
            card_id, f"{len(scenarios)} test scenario(s) are in the description. Review or edit "
            f"them, then add the label {APPROVED} to start writing the tests.{warning}")
        return "scenarios_ready"

    def _write_tests(self, card_id: str, approver: str) -> str:
        card = self._board.card(card_id)
        if any(label in card.labels for label in (TESTS_GENERATING, TESTS_GENERATED)):
            return "already_running"
        if SCENARIOS_GENERATED not in card.labels:
            self._board.add_comment(
                card_id, f"{APPROVED} was added before test scenarios were ready, so nothing was "
                f"started. Wait for {SCENARIOS_GENERATED} and add the label again.")
            return "not_ready"
        base, section = split_section(card.desc)
        if not section or not SCENARIO_HEADING.search(section):
            raise WorkflowError("The description has no test scenarios to write tests from")
        self._board.update_labels(
            card_id, add=(TESTS_GENERATING,), remove=(SCENARIOS_GENERATED, REVIEW_ERROR))
        logger.info("Trello test generation started card_id=%s", card_id)
        pull = self._pull_for(card)
        card_text = f"{card.name}\n{base}"
        passages = self._specification(card_text)
        conftest = (self._pulls.read_file(pull, f"{self._test_dir}/conftest.py") or "")[:CONFTEST_LIMIT]
        sources = self._source_files(pull, passages, f"{section}\n{card_text}")
        if not sources:
            raise WorkflowError(self._no_source_message(pull))
        request = {
            "card": {"title": card.name, "description": base},
            "approved_scenarios": section,
            "specification": passages,
            "source_files": sources,
            "pull_request": pull_payload(pull, TEST_DIFF_LIMIT),
            "conftest": conftest,
        }
        generated = self._tests.write(request)
        if unresolved := unresolved_names(generated):
            # one repair round: say exactly what is missing and show the previous answer
            problems = [f"{sid} uses {', '.join(names)}, which is neither imported nor defined"
                        for sid, names in unresolved.items()]
            generated = self._tests.write(
                {**request, "problems_to_fix": problems, "previous_answer": generated.model_dump()})
        tests, imports, left_out = validate_tests(generated, section, card_text)
        ticket = (TICKET_ID.search(card.name) or TICKET_ID.search(base))
        ticket_id = ticket.group(0) if ticket else card.short_link or card.id
        version = hashlib.sha256(section.encode()).hexdigest()[:12]
        path = f"{self._test_dir}/test_{ticket_id.lower().replace('-', '_')}_scenarios.py"
        content = render_test_file(ticket_id, version, tests, imports)
        skipped = "".join(f"\n- {sid} was left out: {reason}" for sid, reason in left_out)
        body = self._pull_request_body(ticket_id, approver, card, pull, tests, version, left_out)
        publication = Publication(
            pull_url=pull.url, branch=f"qa-assistant/{ticket_id.lower()}-tests", path=path,
            title=f"test: add scenario tests for {ticket_id}", body=body, content=content)
        handover = instructions(ticket_id, publication.branch, pull.head_ref)
        if not self._pulls.can_write:
            self._post_tests(
                card_id, publication,
                f"Tests were written for {len(tests)} scenario(s), but the assistant has no GitHub "
                f"write access, so no pull request was opened. They have not been run.{skipped}\n\n"
                f"{handover}")
            self._board.update_labels(card_id, add=(TESTS_GENERATED,), remove=(TESTS_GENERATING,))
            return "tests_ready_without_pull_request"
        try:
            url = self._pulls.publish(
                pull, branch=publication.branch, files={path: content},
                title=publication.title, body=body)
        except GitHubError as exc:
            # writing the tests took minutes: keep them where a person can reach them
            self._post_tests(
                card_id, publication,
                f"Tests were written for {len(tests)} scenario(s) but could not be pushed. They "
                f"have not been run.{skipped}\n\n{handover}")
            raise WorkflowError(
                f"The tests were written but no pull request could be opened: {exc}") from exc
        self._board.add_comment(
            card_id, f"Tests were written for {len(tests)} scenario(s): {url}\nThey have not been "
            f"run by the assistant; the checks on that pull request will run them. A person must "
            f"review and merge it.{skipped}")
        self._board.update_labels(card_id, add=(TESTS_GENERATED,), remove=(TESTS_GENERATING,))
        return "tests_ready"

    def _post_tests(self, card_id: str, publication: Publication, headline: str) -> None:
        text = render(headline, publication)
        if len(text) > COMMENT_LIMIT:  # a cut comment could not be published; say so instead
            text = (f"{headline}\n\nThe test file is too long for a card comment "
                    f"({len(publication.content)} characters), so it cannot be published from "
                    "here. Run the scenarios again with fewer cases.")
        self._board.add_comment(card_id, text)

    @staticmethod
    def _pull_request_body(ticket: str, approver: str, card: Card, pull: PullRequest,
                           tests: list[tuple[str, str, str]], version: str,
                           left_out: Sequence[tuple[str, str]] = ()) -> str:
        cases = "\n".join(f"- {scenario} verifies {criterion}" for scenario, criterion, _ in tests)
        if left_out:
            cases += "\n\n## Scenarios without a test\n" + "\n".join(
                f"- {scenario}: {reason}" for scenario, reason in left_out)
        return (f"Tests for {ticket} written from the scenarios approved on the Trello card "
                f"\"{card.name}\" by {approver or 'a board member'}.\n\n"
                f"Reviewed change: {pull.url} at `{pull.head_sha[:12]}`.\n"
                f"Approved scenario text: `{version}`.\n\n## Cases\n{cases}\n\n"
                "## Review notes\n- The assistant did not run these tests.\n"
                "- Expected results come from the approved scenarios, not from the code.\n"
                "- Nothing here is merged automatically.")
