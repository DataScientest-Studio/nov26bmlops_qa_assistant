"""Generate pytest tests from a Trello ticket and publish them against its PR."""

import ast
import builtins
import fcntl
import hashlib
import json
import logging
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from backend.adapters.github.pulls import (
    GitHubError,
    PullRequest,
    PullRequests,
    parse_pull_url,
)
from backend.adapters.trello.models import Board, BoardEvent, Card, TrelloError
from backend.api.assistant_api.core.schemas import GeneratedCriterionTest, GeneratedCriterionTests
from backend.api.assistant_api.rag.models import ChunkKind, Retriever
from backend.api.assistant_api.store.documents import refuse_held_out
from backend.api.assistant_api.store.trello import TrelloActionStore
from backend.api.assistant_api.workflow.acceptance import (
    cases_by_criterion,
    parse_criteria,
    ticket_id_of,
)
from backend.api.assistant_api.workflow.generation_support import (
    ALLOWED_IMPORTS,
    PATCHABLE_IMPORTS,
    DIFF_LIMIT,
    MESSAGE_LIMIT,
    SOURCE_FILE_LIMIT,
    SOURCE_FILES,
    SOURCE_TOTAL_LIMIT,
    TESTS_GENERATED,
    TESTS_GENERATING,
    WorkflowError,
    _bound_names,
    _is_test_path,
    excerpt,
    pull_payload,
    redact,
    source_paths,
    unsafe_use,
)

logger = logging.getLogger("qa_assistant.trello")
BARE_MODULE = re.compile(r"[A-Za-z_]\w*(\.\w+)*(\s+as\s+\w+)?")

REFINEMENT_LABEL = "Refinement_Completed"
TEST_GEN_ERROR = "Test_Gen_Error"
CRITERION = re.compile(
    r"(?m)^\s*(?:[-*+]\s*)?(?:\[[ xX]\]\s*)?(AC-\d+-\d+)\s*:\s*(\S.*?)\s*$"
)
RETRIEVAL_K = 3
RETRIEVAL_PASSAGE_LIMIT = 3000
RETRIEVAL_TOTAL_LIMIT = 6500
RETRIEVAL_KINDS = (ChunkKind.TEST, ChunkKind.FIXTURE, ChunkKind.HELPER)
# The JSON payload is capped in ASCII bytes, leaving room for the system prompt,
# response schema, provider framing and the separately capped model output.
REQUEST_PAYLOAD_BYTES = 12000
MIN_CONTEXT_BYTES = 600
# Share of the request kept for the diff, existing tests and fixtures, so that the
# specification and the code under test cannot take everything.
SUPPORTING_SHARE = 0.25


class MissingGeneratedNames(WorkflowError):
    def __init__(self, names: set[str]) -> None:
        self.names = names
        super().__init__(
            "A generated test uses names that are not imported, defined, or fixtures: "
            + ", ".join(sorted(names))
        )


class InvalidGeneratedTestShape(WorkflowError):
    pass


class TestRequestBudgetExceeded(WorkflowError):
    pass


def _payload_size(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=True).encode("ascii"))


def _fit_context_text(payload: dict, target: dict, field: str, text: str, limit: int) -> bool:
    """Fit a text field without exceeding the serialized request budget."""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        target[field] = text[:middle]
        if _payload_size(payload) <= limit:
            low = middle
        else:
            high = middle - 1
    target[field] = text[:low]
    return low > 0


def _python_priority(path: str) -> int:
    if path.endswith(".py"):
        return 1 if _is_test_path(path) else 0
    return 2


def _hint_words(hints: str) -> set[str]:
    return {
        word.lower() for word in re.findall(r"[a-zA-Z]{4,}", hints)
        if word.lower() not in {"with", "their", "from", "that", "into", "when"}
    }


def _relevant_patch(patch: str, hints: str) -> str:
    parts = re.split(r"(?m)(?=^@@ )", patch)
    if len(parts) < 3:
        return patch
    header, hunks = parts[0], parts[1:]
    words = _hint_words(hints)
    hunks.sort(
        key=lambda hunk: -len(words & {
            word.lower() for word in re.findall(r"[a-zA-Z]{4,}", hunk)
        })
    )
    return header + "".join(hunks)


def _relevant_excerpt(source: str, limit: int, hints: str) -> str:
    if len(source) <= limit:
        return source
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return excerpt(source, limit, hints)
    words = _hint_words(hints)
    lines = source.splitlines()
    candidates = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        start = min([node.lineno, *(item.lineno for item in node.decorator_list)])
        end = node.end_lineno or node.lineno
        text = "\n".join(lines[start - 1:end])
        node_words = {word.lower() for word in re.findall(r"[a-zA-Z]{4,}", text)}
        score = len(words & node_words)
        if score:
            if len(text) > 500 and node.body:
                body_start = node.body[0].lineno
                matches = [
                    index for index in range(body_start - 1, end)
                    if words & {
                        word.lower() for word in re.findall(r"[a-zA-Z]{4,}", lines[index])
                    }
                ]
                if matches:
                    selected = set()
                    for index in dict.fromkeys((matches[0], matches[-1])):
                        selected.update(range(max(body_start - 1, index - 1), min(end, index + 2)))
                    text = "\n".join(lines[start - 1:body_start - 1])
                    previous = body_start - 2
                    for index in sorted(selected):
                        if index > previous + 1:
                            text += "\n    # ..."
                        text += "\n" + lines[index]
                        previous = index
            candidates.append((score, start, text))
    if not candidates:
        return excerpt(source, limit, hints)
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return "\n\n".join(item[2] for item in candidates)[:limit]


def _request_for_criterion(
    card: Card,
    criterion: dict[str, str],
    pull: PullRequest,
    specification: list[dict],
    sources: list[dict],
    retrieved: dict[str, list[dict]],
    conftest: str,
    previous: GeneratedCriterionTests,
    repair: dict | None = None,
    approved: Sequence[Mapping[str, Any]] = (),
    limit_bytes: int = REQUEST_PAYLOAD_BYTES,
) -> dict:
    description = "\n".join(
        line for line in card.desc.splitlines()
        if not (match := CRITERION.match(line)) or match.group(1) == criterion["criterion_id"]
    )
    ordered_pull = replace(
        pull,
        files=tuple(
            replace(item, patch=_relevant_patch(item.patch, criterion["text"]))
            for item in sorted(pull.files, key=lambda item: _python_priority(item.path))
        ),
    )
    pull_context = pull_payload(ordered_pull, DIFF_LIMIT)
    if len(pull_context["description"]) > 300:
        pull_context["description"] = pull_context["description"][:300]
        pull_context["description_truncated"] = True
    changed_files = pull_context.pop("files")
    pull_context["files"] = []
    request = {
        "card": {"title": card.name, "description": description},
        "acceptance_criteria": [criterion],
        "allowed_imports": sorted(ALLOWED_IMPORTS | PATCHABLE_IMPORTS),
        "approved_test_cases": [
            {
                "case_id": item["case_id"],
                **{
                    key: item["case"][key]
                    for key in ("title", "level", "preconditions", "steps", "expected")
                },
            }
            for item in approved
        ],
        "specification": [],
        "pull_request": pull_context,
        "source_files_at_pull_head": [],
        "retrieved_current_source": [],
        "retrieved_existing_tests": [],
        "conftest": "",
        "conftest_shortened": bool(conftest),
        "previously_generated_tests": [
            {
                "criterion_id": item.criterion_id,
                "code": item.code[:300],
                "shortened": len(item.code) > 300,
                "function_names": [
                    node.name for node in ast.parse(item.code).body
                    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                ],
            }
            for item in previous.tests
        ],
    }
    if repair is not None:
        request.update(repair)
    if _payload_size(request) > limit_bytes - MIN_CONTEXT_BYTES:
        raise TestRequestBudgetExceeded(
            "The ticket, previously generated tests, or repair details are too large for the "
            "test-generation request budget; reduce the ticket size or use a higher-capacity workflow."
        )

    groups = [
        (request["specification"], specification, "text"),
        (request["source_files_at_pull_head"], sources, "content"),
        (request["pull_request"]["files"], changed_files, "patch"),
        (request["retrieved_existing_tests"], retrieved["tests"], "text"),
        (request["retrieved_current_source"], retrieved["source"], "text"),
    ]
    primary = sum(1 for _, candidates, _ in groups[:2] if candidates)
    groups = [group for group in groups if group[1]]
    for index, (destination, candidates, field) in enumerate(groups):
        free = limit_bytes - _payload_size(request)
        if index < primary:
            share = (free - int(limit_bytes * SUPPORTING_SHARE)) // (primary - index)
        else:
            share = free // (len(groups) - index + bool(conftest))
        limit = _payload_size(request) + max(share, 0)
        for candidate in candidates:
            item = {key: value for key, value in candidate.items() if value is not None}
            item[field] = ""
            if field == "patch":
                item["truncated"] = True
            else:
                item["shortened"] = True
            destination.append(item)
            if field == "patch" and not candidate[field] and _payload_size(request) <= limit:
                item["truncated"] = candidate["truncated"]
                if _payload_size(request) > limit:
                    item["truncated"] = True
                continue
            fitted = _fit_context_text(request, item, field, candidate[field], limit)
            minimum = min(16, len(candidate[field].strip()))
            if not fitted or len(item[field].strip()) < minimum:
                destination.pop()
                continue
            if field == "patch" and not candidate["truncated"] and item[field] == candidate[field]:
                item["truncated"] = False
                if _payload_size(request) > limit:
                    item["truncated"] = True
            elif field != "patch" and not candidate.get("shortened") and item[field] == candidate[field]:
                item["shortened"] = False
                if _payload_size(request) > limit:
                    item["shortened"] = True
    _fit_context_text(request, request, "conftest", conftest, limit_bytes)
    if request["conftest"] == conftest:
        request["conftest_shortened"] = False
        if _payload_size(request) > limit_bytes:
            request["conftest_shortened"] = True
    return request


class TicketTestWriter(Protocol):
    def write(self, data: dict) -> GeneratedCriterionTests: ...


class ApprovedCases(Protocol):
    def approved_cases_for_ticket(self, ticket_id: str) -> list[dict[str, Any]]: ...

    def review_status(self, ticket_id: str) -> dict[str, list[str]]: ...


class TrelloTestGeneration:
    def __init__(
        self,
        *,
        board: Board,
        pulls: PullRequests,
        test_writer: TicketTestWriter,
        actions: TrelloActionStore,
        retriever: Retriever,
        cases: ApprovedCases,
        in_progress: str = "In Progress",
        ready_for_test: str = "Ready for test",
        test_dir: str = "tests",
        secrets: Sequence[str] = (),
        request_bytes: int = REQUEST_PAYLOAD_BYTES,
        lock_path: Path | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._board = board
        self._pulls = pulls
        self._tests = test_writer
        self._actions = actions
        self._retriever = retriever
        self._cases = cases
        self._in_progress = in_progress
        self._ready = ready_for_test
        self._test_dir = test_dir.strip("/") or "tests"
        self._secrets = tuple(secrets)
        self._request_bytes = request_bytes
        self.lock_path = lock_path
        self._clock = clock
        self._lock = threading.Lock()

    def relevant(self, event: BoardEvent) -> bool:
        return (
            event.kind == "card_moved"
            and event.list_before == self._in_progress
            and event.list_after == self._ready
        )

    def enqueue(self, event: BoardEvent) -> str:
        added = self._actions.enqueue(event.action_id, event.card_id, event.kind, self._clock())
        return "queued" if added else "duplicate"

    def run_pending(self) -> None:
        """Handle every stored job, including one a restart interrupted."""
        for action_id, card_id in self._actions.unfinished():
            self._process(action_id, card_id)

    def handle(self, event: BoardEvent) -> str:
        """Queue the event and handle it at once."""
        if not self.relevant(event):
            return "ignored"
        if self.enqueue(event) == "duplicate":
            return "duplicate"
        return self._process(event.action_id, event.card_id)

    def _process(self, action_id: str, card_id: str) -> str:
        with self._lock:
            self._actions.start(action_id)
            logger.info("Trello test generation started action_id=%s card_id=%s",
                        action_id, card_id)
            try:
                outcome = self._generate(self._board.card(card_id))
                self._actions.finish(action_id, "done", outcome)
                logger.info(
                    "Trello test generation completed action_id=%s card_id=%s outcome=%s",
                    action_id, card_id, outcome,
                )
                return outcome
            except Exception as exc:
                message = redact(self._explain(exc), self._secrets)[:MESSAGE_LIMIT]
                logger.error("Trello test generation failed: %s", message)
                self._fail(action_id, card_id, message)
                return "failed"

    @staticmethod
    def _explain(exc: Exception) -> str:
        if isinstance(exc, (WorkflowError, TrelloError, GitHubError)):
            return str(exc)
        if type(exc).__name__ == "StructuredOutputValidationError":
            return (
                "The model answered twice in a format that could not be read. "
                "Move the card back to In Progress and to Ready for test again to retry."
            )
        if type(exc).__name__ in ("TestGenerationFormatError", "TestGenerationRateLimitError"):
            return str(exc)
        if "prompt injection" in str(exc).lower():
            return (
                "The model gateway rejected the request as a possible prompt injection. "
                "Ask a maintainer to check the gateway filter."
            )
        return f"{type(exc).__name__} while generating tests"

    def _fail(self, action_id: str, card_id: str, message: str) -> None:
        try:
            self._board.update_labels(card_id, add=(TEST_GEN_ERROR,), remove=(TESTS_GENERATING,))
            self._board.add_comment(
                card_id,
                f"The assistant could not finish generating tests: {message}\n\n"
                f"Fix the cause, then move the card back to {self._in_progress} and to "
                f"{self._ready} again to retry.",
            )
        except Exception as exc:
            logger.error("Could not report the test-generation failure: %s", type(exc).__name__)
        self._actions.finish(action_id, "failed", message)

    def _retrieve(
        self, queries: Sequence[str], kinds: Sequence[ChunkKind]
    ) -> list[dict[str, str | int | None]]:
        found: dict[str, dict[str, str | int | None]] = {}
        used = 0
        for query in queries:
            if used >= RETRIEVAL_TOTAL_LIMIT:
                break
            try:
                passages = self._retriever.search(
                    query[:800], k=RETRIEVAL_K, kind=kinds
                )
            except Exception as exc:
                logger.error("Trello test-generation retrieval failed: %s", type(exc).__name__)
                raise WorkflowError(
                    f"RAG retrieval failed while looking for {kinds[0].value} context"
                ) from exc
            for passage in passages:
                chunk = passage.chunk
                if chunk.key in found:
                    continue
                room = min(RETRIEVAL_PASSAGE_LIMIT, RETRIEVAL_TOTAL_LIMIT - used)
                if room <= 0:
                    break
                text = chunk.text[:room]
                found[chunk.key] = {
                    "kind": chunk.kind.value,
                    "source": chunk.source,
                    "version": chunk.version,
                    "sha": chunk.sha,
                    "symbol": chunk.symbol,
                    "line": chunk.line,
                    "section": chunk.section,
                    "heading": chunk.heading,
                    "text": text,
                }
                used += len(text)
        return list(found.values())

    def _specification(
        self, criteria: Sequence[dict[str, str]]
    ) -> list[dict[str, str | int | None]]:
        return self._retrieve(
            [item["criterion_id"] + " " + item["text"] for item in criteria],
            (ChunkKind.SPEC,),
        )

    def _retrieval_context(
        self,
        criteria: Sequence[dict[str, str]],
        pull: PullRequest,
    ) -> dict[str, list[dict[str, str | int | None]]]:
        criterion_queries = [
            item["criterion_id"] + " " + item["text"] for item in criteria
        ]
        change_queries = [
            f"{item.path} {item.patch[:700]}"
            for item in pull.files
            if item.patch
        ]
        queries = [*criterion_queries, pull.title + " " + pull.body, *change_queries]
        return {
            "source": self._retrieve(queries, (ChunkKind.SOURCE,)),
            "tests": self._retrieve(queries, RETRIEVAL_KINDS),
        }

    @staticmethod
    def _criteria(description: str) -> list[dict[str, str]]:
        try:
            criteria = parse_criteria(description)
        except ValueError as exc:
            raise WorkflowError(str(exc)) from exc
        if not criteria:
            raise WorkflowError("The ticket has no AC-<ticket>-<number> acceptance criteria")
        return [{"criterion_id": key, "text": value} for key, value in criteria.items()]

    def _source_files(
        self, pull: PullRequest, passages: Sequence[dict], hints: str
    ) -> list[dict]:
        files, used = [], 0
        paths = source_paths(passages, pull)
        changed = {item.path for item in pull.files if item.status != "removed"}
        paths.sort(key=lambda path: path not in changed)
        for path in paths:
            if len(files) >= SOURCE_FILES or used >= SOURCE_TOTAL_LIMIT:
                break
            source = self._pulls.read_file(pull, path)
            if not source:
                continue
            text = _relevant_excerpt(
                source, min(SOURCE_FILE_LIMIT, SOURCE_TOTAL_LIMIT - used), hints
            )
            used += len(text)
            files.append(
                {
                    "path": path,
                    "at_commit": pull.head_sha[:12],
                    "shortened": len(text) < len(source),
                    "content": text,
                }
            )
        return files

    def _not_generated(self, card: Card, reason: str) -> str:
        self._board.add_comment(card.id, f"QA Assistant: no tests were generated. {reason}")
        return "not_ready"

    def _generate(self, card: Card) -> str:
        if card.list_name != self._ready:
            return "ignored"
        if REFINEMENT_LABEL not in card.labels:
            return self._not_generated(card, f"The card has no {REFINEMENT_LABEL} label.")
        urls = [item.url for item in card.attachments if parse_pull_url(item.url)]
        if len(urls) != 1:
            return self._not_generated(card, "Attach exactly one GitHub pull request to the card.")
        criteria = self._criteria(card.desc)
        ticket_id = ticket_id_of(card.name)
        if pending := _pending_review(self._cases.review_status(ticket_id)):
            return self._not_generated(
                card, f"{pending} Finish the review, then move the card back and forth again."
            )
        approved = cases_by_criterion(
            {item["criterion_id"]: item["text"] for item in criteria},
            self._cases.approved_cases_for_ticket(ticket_id),
        )
        if not approved:
            return self._not_generated(
                card,
                "No acceptance criterion has an approved test case. Approve the cases in the "
                "Test Cases page, then move the card back and forth again.",
            )
        self._board.update_labels(
            card.id, add=(TESTS_GENERATING,), remove=(TESTS_GENERATED, TEST_GEN_ERROR)
        )
        pull = self._pulls.get(urls[0])
        if pull.head_repo != pull.base_repo:
            raise WorkflowError(
                "Fork pull requests are not supported for generated test publishing"
            )
        if not self._pulls.can_write:
            raise WorkflowError(
                "GITHUB_TOKEN is not set, so the generated tests cannot be published"
            )
        refuse_held_out("trello", card.name + "\n" + card.desc)
        conftest = self._pulls.read_file(pull, f"{self._test_dir}/conftest.py") or ""
        generated = GeneratedCriterionTests(imports=[], tests=[], left_out=[
            {"criterion_id": item["criterion_id"], "reason": "It has no approved test case."}
            for item in criteria if item["criterion_id"] not in approved
        ])
        for criterion in criteria:
            criterion_id = criterion["criterion_id"]
            if criterion_id not in approved:
                continue
            result = self._write_for(card, criterion, pull, conftest, generated,
                                     approved[criterion_id])
            generated.imports.extend(result.imports)
            generated.tests.extend(result.tests)
            generated.left_out.extend(result.left_out)
        accepted, imports, omitted = validate_criterion_tests(
            generated, criteria, require_tests=False, case_ids=_case_ids(approved)
        )
        if not accepted:
            details = "; ".join(
                f"{item['criterion_id']}: {item['reason']}" for item in omitted
            )
            raise WorkflowError(
                "The model did not generate any tests for the ticket criteria"
                + (f": {details}" if details else "")
            )
        return self._publish(card, pull, ticket_id, criteria, approved, accepted, imports, omitted)

    def _write_for(
        self,
        card: Card,
        criterion: dict[str, str],
        pull: PullRequest,
        conftest: str,
        generated: GeneratedCriterionTests,
        cases: Sequence[Mapping[str, Any]],
    ) -> GeneratedCriterionTests:
        batch = [criterion]
        specification = self._specification(batch)
        retrieved = self._retrieval_context(batch, pull)
        sources = self._source_files(pull, specification, criterion["text"])

        def request(previous: GeneratedCriterionTests, repair: dict | None = None) -> dict:
            return _request_for_criterion(
                card, criterion, pull, specification, sources, retrieved, conftest, previous,
                repair=repair, approved=cases, limit_bytes=self._request_bytes,
            )

        case_ids = {criterion["criterion_id"]: {item["case_id"] for item in cases}}
        result = self._tests.write(request(generated))
        try:
            try:
                validate_criterion_tests(result, batch, require_tests=False, case_ids=case_ids)
            except WorkflowError as exc:
                if isinstance(exc, MissingGeneratedNames) and exc.names == {"pytest"}:
                    result = result.model_copy(
                        update={"imports": [*result.imports, "import pytest"]}
                    )
                else:
                    # One correction. Nothing has run, and the new answer passes the
                    # same checks.
                    feedback = {"problems_to_fix": [str(exc)]}
                    try:
                        repair_request = request(
                            generated, {**feedback, "previous_answer": result.model_dump()}
                        )
                    except TestRequestBudgetExceeded:
                        logger.info("Regenerating tests without oversized previous answer")
                        repair_request = request(generated, feedback)
                    result = self._tests.write(repair_request)
                validate_criterion_tests(result, batch, require_tests=False, case_ids=case_ids)
        except WorkflowError as exc:
            # A refused answer costs its own criterion only; none of its code is used.
            logger.warning("Generated tests refused criterion_id=%s", criterion["criterion_id"])
            return GeneratedCriterionTests(imports=[], tests=[], left_out=[
                {"criterion_id": criterion["criterion_id"], "reason": str(exc)[:300]}
            ])
        if len(cases) > 1 and _shared_blocks(result):
            return self._separate_tests(result, batch, case_ids, generated, request)
        return result

    def _separate_tests(
        self,
        result: GeneratedCriterionTests,
        batch: Sequence[dict[str, str]],
        case_ids: Mapping[str, set[str]],
        generated: GeneratedCriterionTests,
        request: Callable[..., dict],
    ) -> GeneratedCriterionTests:
        """Ask once for one item per test, so that each test names its own case.

        The answer already passed every check, so it is kept unless the new one passes
        them too, has no fewer tests and shares fewer items.
        """
        problem = {"problems_to_fix": [
            "Several test functions share one tests item and so one case_id. Put each test "
            "function in its own tests item with the case_id of the case it follows."
        ]}
        try:
            try:
                repair = request(generated, {**problem, "previous_answer": result.model_dump()})
            except TestRequestBudgetExceeded:
                return result
            corrected = self._tests.write(repair)
            validate_criterion_tests(corrected, batch, require_tests=False, case_ids=case_ids)
        except Exception as exc:
            logger.warning("Keeping the first test answer: %s", type(exc).__name__)
            return result
        if (_function_count(corrected) >= _function_count(result)
                and _shared_blocks(corrected) < _shared_blocks(result)):
            return corrected
        return result

    def _publish(
        self,
        card: Card,
        pull: PullRequest,
        ticket_id: str,
        criteria: Sequence[dict[str, str]],
        approved: Mapping[str, Sequence[Mapping[str, Any]]],
        accepted: Sequence[GeneratedCriterionTest],
        imports: Sequence[str],
        omitted: Sequence[dict[str, str]],
    ) -> str:
        safe_ticket = re.sub(r"[^a-zA-Z0-9_-]", "_", ticket_id).lower()
        stem = f"{self._test_dir}/test_{safe_ticket.replace('-', '_')}_acceptance_criteria"
        path = f"{stem}.py"
        if self._pulls.read_file(pull, path) is not None:
            # Tests merged earlier may carry a reviewer's edits; never write over them.
            path = f"{stem}_{pull.head_sha[:7]}.py"
        content = render_criterion_tests(ticket_id, pull, accepted, imports)
        uncovered = _cases_without_test(approved, accepted)
        url = self._pulls.publish(
            pull,
            branch=f"qa-assistant/{safe_ticket}-tests-{pull.head_sha[:7]}",
            files={path: content},
            title=f"test: add generated tests for {ticket_id}",
            body=generated_test_pr_body(
                ticket_id, card, pull, criteria, accepted, omitted, uncovered
            ),
        )
        omitted_text = "".join(
            f"\n- {item['criterion_id']} was left out: {item['reason']}" for item in omitted
        )
        if uncovered:
            omitted_text += f"\n- {_unmarked_cases(uncovered)}"
        self._board.add_comment(
            card.id,
            f"Generated pytest tests for {len(accepted)} test group(s): {url}\n"
            "The assistant did not run them; CI will run the checks on that pull request. "
            "Review and merge it before the card moves to Done."
            f"{omitted_text}",
        )
        self._board.update_labels(
            card.id, add=(TESTS_GENERATED,), remove=(TESTS_GENERATING, TEST_GEN_ERROR)
        )
        return "tests_ready"


def _functions(code: str) -> list[str]:
    """The source of each top-level test function, with its comments and decorators."""
    lines = code.splitlines()
    ends = [node.end_lineno for node in ast.parse(code).body]
    return [
        "\n".join(lines[start:end]).strip("\n")
        for start, end in zip([0, *ends[:-1]], ends)
    ]


def _function_count(answer: GeneratedCriterionTests) -> int:
    return sum(len(ast.parse(item.code).body) for item in answer.tests)


def _shared_blocks(answer: GeneratedCriterionTests) -> int:
    return sum(len(ast.parse(item.code).body) > 1 for item in answer.tests)


def _pending_review(status: Mapping[str, Sequence[str]]) -> str:
    reasons = [
        ("drafts", "These draft cases have no decision yet"),
        ("indexing", "These approved cases are still being indexed"),
        ("failed", "Indexing failed for these approved cases"),
    ]
    return " ".join(
        f"{text}: {', '.join(status[key])}." for key, text in reasons if status.get(key)
    )


def _case_ids(approved: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, set[str]]:
    return {key: {item["case_id"] for item in cases} for key, cases in approved.items()}


def _unmarked_cases(cases: Sequence[str]) -> str:
    return (
        f"No generated test is marked with: {', '.join(cases)}. Check the test file; "
        "a test may still cover it."
    )


def _cases_without_test(
    approved: Mapping[str, Sequence[Mapping[str, Any]]],
    tests: Sequence[GeneratedCriterionTest],
) -> list[str]:
    tested = {item.case_id for item in tests}
    wanted = {item["case_id"] for cases in approved.values() for item in cases}
    return sorted(wanted - tested)


def validate_criterion_tests(
    generated: GeneratedCriterionTests, criteria: Sequence[dict[str, str]],
    *, require_tests: bool = True,
    case_ids: Mapping[str, set[str]] | None = None,
) -> tuple[list[GeneratedCriterionTest], list[str], list[dict[str, str]]]:
    criterion_ids = {item["criterion_id"] for item in criteria}
    imports: list[str] = []
    for entry in generated.imports:
        # Models often list a module name without the keyword; the result is checked below.
        line = f"import {entry.strip()}" if BARE_MODULE.fullmatch(entry.strip()) else entry
        try:
            tree = ast.parse(line)
        except SyntaxError as exc:
            raise WorkflowError(f"A generated import is not valid Python: {exc.msg}") from exc
        if not tree.body or not all(
            isinstance(node, ast.Import | ast.ImportFrom) for node in tree.body
        ):
            raise InvalidGeneratedTestShape(
                f"The generated imports contain something other than imports: {line[:80]!r}"
            )
        if bad := unsafe_use(tree):
            # Nothing has run, and the corrected answer passes the same filter.
            raise InvalidGeneratedTestShape(
                f"A generated import uses {bad!r}, which is not allowed; "
                "use pytest fixtures such as monkeypatch and tmp_path instead"
            )
        imports.append(line.strip())

    tests: list[GeneratedCriterionTest] = []
    trees = []
    function_names: set[str] = set()
    function_bodies: set[str] = set()
    for item in generated.tests:
        if item.criterion_id not in criterion_ids:
            raise WorkflowError(
                f"The model generated a test for criterion {item.criterion_id}, "
                "which is not on the ticket"
            )
        if case_ids is not None:
            if item.case_id and item.case_id not in case_ids.get(item.criterion_id, set()):
                raise WorkflowError(
                    f"A generated test names case {item.case_id}, which is not an approved "
                    f"case of {item.criterion_id}"
                )
            if not item.case_id and not item.extra_reason.strip():
                raise WorkflowError(
                    f"A test for {item.criterion_id} follows no approved case and gives no reason"
                )
        try:
            tree = ast.parse(item.code)
        except SyntaxError as exc:
            raise WorkflowError(f"A generated test is not valid Python: {exc.msg}") from exc
        test_functions = [
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        ]
        if not test_functions:
            raise WorkflowError(
                f"The generated code for {item.criterion_id} defines no test_ function"
            )
        if len({node.name for node in test_functions}) != len(test_functions):
            raise WorkflowError(
                f"The generated code for {item.criterion_id} repeats a test function name"
            )
        if len(test_functions) != len(tree.body):
            raise InvalidGeneratedTestShape(
                f"The generated code for {item.criterion_id} must contain only top-level test functions"
            )
        if bad := unsafe_use(tree):
            raise WorkflowError(f"A generated test uses {bad!r}, which is not allowed")
        duplicate_names = function_names & {node.name for node in test_functions}
        if duplicate_names:
            raise WorkflowError(
                f"Generated tests duplicate function {sorted(duplicate_names)[0]}"
            )
        for node in test_functions:
            signature_and_body = type(node).__name__ + ast.dump(
                ast.Module(
                    body=[ast.FunctionDef(
                        name="test_generated", args=node.args, body=node.body,
                        decorator_list=node.decorator_list, returns=node.returns,
                        type_comment=node.type_comment,
                        type_params=getattr(node, "type_params", []),
                    )],
                    type_ignores=[],
                ),
                include_attributes=False,
            )
            if signature_and_body in function_bodies:
                raise WorkflowError("Generated tests contain duplicate test behavior")
            function_bodies.add(signature_and_body)
        function_names.update(node.name for node in test_functions)
        trees.append(tree)
        tests.append(item.model_copy(update={"code": item.code.strip()}))
    if not tests and require_tests:
        raise WorkflowError("The model did not generate any tests for the ticket criteria")

    bound = set(dir(builtins))
    for line in imports:
        bound |= _bound_names(ast.parse(line))
    for tree in trees:
        bound |= _bound_names(tree)
    missing: set[str] = set()
    for tree in trees:
        used = {
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        }
        missing.update(used - bound)
    if missing:
        raise MissingGeneratedNames(missing)

    omitted: list[dict[str, str]] = []
    for item in generated.left_out:
        if item.criterion_id not in criterion_ids:
            raise WorkflowError(
                f"The model omitted criterion {item.criterion_id}, which is not on the ticket"
            )
        omitted.append({"criterion_id": item.criterion_id, "reason": item.reason.strip()})
    generated_ids = {item.criterion_id for item in tests}
    omitted_ids = [item["criterion_id"] for item in omitted]
    if len(omitted_ids) != len(set(omitted_ids)):
        raise WorkflowError("The model reported the same omitted criterion more than once")
    if generated_ids & set(omitted_ids):
        raise WorkflowError("The model both generated and omitted a ticket criterion")
    unreported_ids = criterion_ids - generated_ids - set(omitted_ids)
    if unreported_ids:
        raise WorkflowError(
            "The model did not generate tests or explain why for: "
            + ", ".join(sorted(unreported_ids))
        )
    return tests, imports, omitted


def render_criterion_tests(
    ticket_id: str,
    pull: PullRequest,
    tests: Sequence[GeneratedCriterionTest],
    imports: Sequence[str],
) -> str:
    version = hashlib.sha256(f"{pull.head_sha}:{ticket_id}".encode()).hexdigest()[:12]
    lines = [
        "# aigen: tests generated from approved test cases",
        f"# source PR: {pull.url} at {pull.head_sha[:12]}",
        "",
        *dict.fromkeys(imports),
        "",
    ]
    for item in tests:
        functions = _functions(item.code)
        for function in functions:
            lines.extend([
                "",
                "# aigen",
                f"# ticket: {ticket_id} criterion: {item.criterion_id} "
                f"case: {item.case_id or 'none'} report: {version}",
            ])
            if len(functions) > 1:
                lines.append("# written together with other tests: check which case it follows")
            if not item.case_id:
                reason = " ".join(item.extra_reason.split())[:200]
                lines.append(f"# extra test, check the expected result: {reason}")
            lines.extend([function, ""])
    return "\n".join(lines).rstrip() + "\n"


def generated_test_pr_body(
    ticket_id: str,
    card: Card,
    pull: PullRequest,
    criteria: Sequence[dict[str, str]],
    tests: Sequence[GeneratedCriterionTest],
    omitted: Sequence[dict[str, str]],
    uncovered_cases: Sequence[str] = (),
) -> str:
    covered = {item.criterion_id for item in tests}
    sections = [
        f"Generated pytest tests for {ticket_id} from Trello ticket `{card.name}`.",
        "",
        f"Source pull request: {pull.url} at `{pull.head_sha[:12]}`.",
        "",
        "## Ticket criteria",
        *[
            f"- {'Tested' if item['criterion_id'] in covered else 'Not tested'} — "
            f"{item['criterion_id']}: {item['text']}"
            for item in criteria
        ],
    ]
    if omitted:
        sections.extend(
            [
                "",
                "## Criteria without tests",
                *[f"- {item['criterion_id']}: {item['reason']}" for item in omitted],
            ]
        )
    if uncovered_cases:
        sections.extend(["", _unmarked_cases(uncovered_cases)])
    extras = [item for item in tests if not item.case_id]
    if extras:
        sections.extend(["", f"{len(extras)} extra test(s) follow no approved case; check them."])
    sections.extend(
        [
            "",
            "## Notes",
            "- The assistant did not run these tests; CI should run them.",
            "- Review the tests before merging. Nothing is merged automatically.",
        ]
    )
    return "\n".join(sections)


class TrelloTestGenerationWorker:
    def __init__(self, automation: TrelloTestGeneration):
        self._automation = automation
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="test-generation", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        path = self._automation.lock_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as lock:
            while not self._stop.is_set():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self._stop.wait(2)
            while not self._stop.is_set():
                try:
                    self._automation.run_pending()
                except Exception as exc:  # one bad job must not stop the worker
                    logger.error("Test generation worker failed error_type=%s", type(exc).__name__)
                self._stop.wait(2)
