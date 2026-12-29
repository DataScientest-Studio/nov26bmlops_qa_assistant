"""Generate pytest tests from a Trello ticket and publish them against its PR."""

import ast
import builtins
import hashlib
import json
import logging
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Protocol

from backend.adapters.github.pulls import (
    GitHubError,
    PullRequest,
    PullRequests,
    parse_pull_url,
)
from backend.adapters.trello.models import Board, BoardEvent, Card, TrelloError
from backend.api.assistant_api.core.schemas import GeneratedCriterionTests
from backend.api.assistant_api.rag.models import ChunkKind, Retriever
from backend.api.assistant_api.store.documents import refuse_held_out
from backend.api.assistant_api.store.trello import TrelloActionStore
from backend.api.assistant_api.workflow.trello import (
    DIFF_LIMIT,
    FORBIDDEN_NAMES,
    MESSAGE_LIMIT,
    SOURCE_FILE_LIMIT,
    SOURCE_FILES,
    SOURCE_TOTAL_LIMIT,
    TESTS_GENERATED,
    TESTS_GENERATING,
    TICKET_ID,
    WorkflowError,
    _bound_names,
    _is_test_path,
    _names,
    excerpt,
    pull_payload,
    redact,
    source_paths,
)

logger = logging.getLogger("qa_assistant.trello")

REQUIRED_LABELS = ("TC_Gen_Completed", "Refinement_Completed")
TEST_GEN_ERROR = "Test_Gen_Error"
CRITERION = re.compile(
    r"(?m)^\s*(?:[-*+]\s*)?(?:\[[ xX]\]\s*)?(AC-\d+-\d+)\s*:\s*(\S.*?)\s*$"
)
RETRIEVAL_K = 3
RETRIEVAL_PASSAGE_LIMIT = 1800
RETRIEVAL_TOTAL_LIMIT = 6500
RETRIEVAL_KINDS = (ChunkKind.TEST, ChunkKind.FIXTURE, ChunkKind.HELPER)
# The JSON payload is capped in ASCII bytes, leaving room for the system prompt,
# response schema, provider framing and the separately capped model output.
REQUEST_PAYLOAD_BYTES = 2600
MIN_CONTEXT_BYTES = 600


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
    if _payload_size(request) > REQUEST_PAYLOAD_BYTES - MIN_CONTEXT_BYTES:
        raise TestRequestBudgetExceeded(
            "The ticket, previously generated tests, or repair details are too large for the "
            "test-generation request budget; reduce the ticket size or use a higher-capacity workflow."
        )

    groups = [
        (request["source_files_at_pull_head"], sources, "content"),
        (request["pull_request"]["files"], changed_files, "patch"),
        (request["retrieved_existing_tests"], retrieved["tests"], "text"),
        (request["retrieved_current_source"], retrieved["source"], "text"),
        (request["specification"], specification, "text"),
    ]
    groups = [group for group in groups if group[1]]
    for index, (destination, candidates, field) in enumerate(groups):
        remaining_groups = len(groups) - index + bool(conftest)
        quota = (REQUEST_PAYLOAD_BYTES - _payload_size(request)) // remaining_groups
        limit = _payload_size(request) + quota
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
    _fit_context_text(request, request, "conftest", conftest, REQUEST_PAYLOAD_BYTES)
    if request["conftest"] == conftest:
        request["conftest_shortened"] = False
        if _payload_size(request) > REQUEST_PAYLOAD_BYTES:
            request["conftest_shortened"] = True
    return request


class TicketTestWriter(Protocol):
    def write(self, data: dict) -> GeneratedCriterionTests: ...


class TrelloTestGeneration:
    def __init__(
        self,
        *,
        board: Board,
        pulls: PullRequests,
        test_writer: TicketTestWriter,
        actions: TrelloActionStore,
        retriever: Retriever,
        in_progress: str = "In Progress",
        ready_for_test: str = "Ready for test",
        test_dir: str = "tests",
        secrets: Sequence[str] = (),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._board = board
        self._pulls = pulls
        self._tests = test_writer
        self._actions = actions
        self._retriever = retriever
        self._in_progress = in_progress
        self._ready = ready_for_test
        self._test_dir = test_dir.strip("/") or "tests"
        self._secrets = tuple(secrets)
        self._clock = clock
        self._lock = threading.Lock()

    def relevant(self, event: BoardEvent) -> bool:
        return (
            event.kind == "card_moved"
            and event.list_before == self._in_progress
            and event.list_after == self._ready
        )

    def eligible(self, event: BoardEvent, card: Card) -> bool:
        return is_test_generation_eligible(
            event,
            card,
            in_progress=self._in_progress,
            ready_for_test=self._ready,
        )

    def handle(self, event: BoardEvent, card: Card | None = None) -> str:
        if not self.relevant(event):
            return "ignored"
        card = card or self._board.card(event.card_id)
        if not self.eligible(event, card):
            return "ignored"
        if not self._actions.claim(event.action_id, event.card_id, event.kind, self._clock()):
            logger.info(
                "Trello test-generation duplicate action_id=%s card_id=%s",
                event.action_id,
                event.card_id,
            )
            return "duplicate"
        logger.info(
            "Trello test generation started action_id=%s card_id=%s",
            event.action_id,
            event.card_id,
        )
        with self._lock:
            try:
                if TESTS_GENERATING in card.labels:
                    outcome = "already_running"
                else:
                    outcome = self._generate(card)
                self._actions.finish(event.action_id, "done", outcome)
                logger.info(
                    "Trello test generation completed action_id=%s card_id=%s outcome=%s",
                    event.action_id,
                    event.card_id,
                    outcome,
                )
                return outcome
            except Exception as exc:
                message = redact(self._explain(exc), self._secrets)[:MESSAGE_LIMIT]
                logger.error("Trello test generation failed: %s", message)
                self._fail(event, message)
                return "failed"

    @staticmethod
    def _explain(exc: Exception) -> str:
        if isinstance(exc, (WorkflowError, TrelloError, GitHubError)):
            return str(exc)
        if type(exc).__name__ == "StructuredOutputValidationError":
            return (
                "The model answered twice in a format that could not be read. "
                "Move the card to Ready for test again to retry."
            )
        if type(exc).__name__ in ("TestGenerationFormatError", "TestGenerationRateLimitError"):
            return str(exc)
        if "prompt injection" in str(exc).lower():
            return (
                "The model gateway rejected the request as a possible prompt injection. "
                "Ask a maintainer to check the gateway filter."
            )
        return f"{type(exc).__name__} while generating tests"

    def _fail(self, event: BoardEvent, message: str) -> None:
        try:
            self._board.update_labels(
                event.card_id, add=(TEST_GEN_ERROR,), remove=(TESTS_GENERATING,)
            )
            self._board.add_comment(
                event.card_id,
                f"The assistant could not finish generating tests: {message}\n\n"
                f"Fix the cause, then move the card to {self._ready} again to retry.",
            )
        except Exception as exc:
            logger.error("Could not report the test-generation failure: %s", type(exc).__name__)
        self._actions.finish(event.action_id, "failed", message)

    @staticmethod
    def _criteria(description: str) -> list[dict[str, str]]:
        criteria: dict[str, str] = {}
        for criterion_id, text in CRITERION.findall(description):
            normalized = text.strip()
            if criterion_id in criteria and criteria[criterion_id] != normalized:
                raise WorkflowError(f"The ticket repeats {criterion_id} with different text")
            criteria[criterion_id] = normalized
        if not criteria:
            raise WorkflowError("The ticket description has no readable acceptance criteria")
        return [{"criterion_id": key, "text": value} for key, value in criteria.items()]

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

    def _pull_for(self, card: Card) -> PullRequest:
        urls = [item.url for item in card.attachments if parse_pull_url(item.url)]
        if len(urls) != 1:
            raise WorkflowError("Exactly one valid GitHub pull request must be attached")
        return self._pulls.get(urls[0])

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

    def _generate(self, card: Card) -> str:
        self._board.update_labels(
            card.id, add=(TESTS_GENERATING,), remove=(TESTS_GENERATED, TEST_GEN_ERROR)
        )
        pull = self._pull_for(card)
        if pull.head_repo != pull.base_repo:
            raise WorkflowError(
                "Fork pull requests are not supported for generated test publishing"
            )
        if not self._pulls.can_write:
            raise WorkflowError(
                "GITHUB_TOKEN is not set, so the generated tests cannot be published"
            )
        criteria = self._criteria(card.desc)
        refuse_held_out("trello", card.name + "\n" + card.desc)
        conftest = self._pulls.read_file(pull, f"{self._test_dir}/conftest.py") or ""
        generated = GeneratedCriterionTests(imports=[], tests=[], left_out=[])
        for criterion in criteria:
            batch = [criterion]
            specification = self._specification(batch)
            retrieved = self._retrieval_context(batch, pull)
            sources = self._source_files(pull, specification, criterion["text"])
            request = _request_for_criterion(
                card, criterion, pull, specification, sources, retrieved, conftest, generated
            )
            result = self._tests.write(request)
            try:
                validate_criterion_tests(result, batch, require_tests=False)
            except (MissingGeneratedNames, InvalidGeneratedTestShape) as exc:
                if isinstance(exc, MissingGeneratedNames) and exc.names == {"pytest"}:
                    result = result.model_copy(
                        update={"imports": [*result.imports, "import pytest"]}
                    )
                else:
                    feedback = {"problems_to_fix": [str(exc)]}
                    try:
                        repair_request = _request_for_criterion(
                            card, criterion, pull, specification, sources, retrieved, conftest,
                            generated, repair={**feedback, "previous_answer": result.model_dump()},
                        )
                    except TestRequestBudgetExceeded:
                        logger.info("Regenerating tests without oversized previous answer")
                        repair_request = _request_for_criterion(
                            card, criterion, pull, specification, sources, retrieved, conftest,
                            generated, repair=feedback,
                        )
                    result = self._tests.write(repair_request)
                validate_criterion_tests(result, batch, require_tests=False)
            generated.imports.extend(result.imports)
            generated.tests.extend(result.tests)
            generated.left_out.extend(result.left_out)
        accepted, imports, omitted = validate_criterion_tests(
            generated, criteria, require_tests=False
        )
        if not accepted:
            details = "; ".join(
                f"{item['criterion_id']}: {item['reason']}" for item in omitted
            )
            raise WorkflowError(
                "The model did not generate any tests for the ticket criteria"
                + (f": {details}" if details else "")
            )
        ticket = TICKET_ID.search(card.name) or TICKET_ID.search(card.desc)
        ticket_id = ticket.group(0) if ticket else card.short_link or card.id
        safe_ticket = re.sub(r"[^a-zA-Z0-9_-]", "_", ticket_id).lower()
        file_ticket = safe_ticket.replace("-", "_")
        path = f"{self._test_dir}/test_{file_ticket}_acceptance_criteria.py"
        content = render_criterion_tests(ticket_id, pull, accepted, imports)
        branch = f"qa-assistant/{safe_ticket}-tests"
        body = generated_test_pr_body(ticket_id, card, pull, criteria, accepted, omitted)
        url = self._pulls.publish(
            pull,
            branch=branch,
            files={path: content},
            title=f"test: add generated tests for {ticket_id}",
            body=body,
        )
        omitted_text = "".join(
            f"\n- {item['criterion_id']} was left out: {item['reason']}"
            for item in omitted
        )
        self._board.add_comment(
            card.id,
            f"Generated pytest tests for {len(accepted)} test group(s): {url}\n"
            "The assistant did not run them; CI will run the checks on that pull request."
            f"{omitted_text}",
        )
        self._board.update_labels(
            card.id, add=(TESTS_GENERATED,), remove=(TESTS_GENERATING, TEST_GEN_ERROR)
        )
        return "tests_ready"


def validate_criterion_tests(
    generated: GeneratedCriterionTests, criteria: Sequence[dict[str, str]],
    *, require_tests: bool = True,
) -> tuple[list[tuple[str, str]], list[str], list[dict[str, str]]]:
    criterion_ids = {item["criterion_id"] for item in criteria}
    imports: list[str] = []
    for line in generated.imports:
        try:
            tree = ast.parse(line)
        except SyntaxError as exc:
            raise WorkflowError(f"A generated import is not valid Python: {exc.msg}") from exc
        if not tree.body or not all(
            isinstance(node, ast.Import | ast.ImportFrom) for node in tree.body
        ):
            raise WorkflowError("The generated imports contain something other than imports")
        if bad := _names(tree) & FORBIDDEN_NAMES:
            raise WorkflowError(f"A generated import uses {sorted(bad)[0]!r}, which is not allowed")
        imports.append(line.strip())

    tests: list[tuple[str, str]] = []
    trees = []
    function_names: set[str] = set()
    function_bodies: set[str] = set()
    for item in generated.tests:
        if item.criterion_id not in criterion_ids:
            raise WorkflowError(
                f"The model generated a test for criterion {item.criterion_id}, "
                "which is not on the ticket"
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
        if bad := _names(tree) & FORBIDDEN_NAMES:
            raise WorkflowError(
                f"A generated test uses {sorted(bad)[0]!r}, which is not allowed"
            )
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
        tests.append((item.criterion_id, item.code.strip()))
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
    generated_ids = {criterion_id for criterion_id, _ in tests}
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


def is_test_generation_eligible(
    event: BoardEvent,
    card: Card,
    *,
    in_progress: str = "In Progress",
    ready_for_test: str = "Ready for test",
) -> bool:
    pull_urls = [item.url for item in card.attachments if parse_pull_url(item.url)]
    return (
        event.kind == "card_moved"
        and event.list_before == in_progress
        and event.list_after == ready_for_test
        and card.list_name == ready_for_test
        and all(label in card.labels for label in REQUIRED_LABELS)
        and len(pull_urls) == 1
    )


def render_criterion_tests(
    ticket_id: str,
    pull: PullRequest,
    tests: Sequence[tuple[str, str]],
    imports: Sequence[str],
) -> str:
    version = hashlib.sha256(f"{pull.head_sha}:{ticket_id}".encode()).hexdigest()[:12]
    lines = [
        "# aigen: tests generated from ticket acceptance criteria",
        f"# source PR: {pull.url} at {pull.head_sha[:12]}",
        f"# ticket: {ticket_id} report: {version}",
        "",
        *dict.fromkeys(imports),
        "",
    ]
    for criterion_id, code in tests:
        lines.extend(["", f"# aigen: criterion {criterion_id}", code, ""])
    return "\n".join(lines).rstrip() + "\n"


def generated_test_pr_body(
    ticket_id: str,
    card: Card,
    pull: PullRequest,
    criteria: Sequence[dict[str, str]],
    tests: Sequence[tuple[str, str]],
    omitted: Sequence[dict[str, str]],
) -> str:
    covered = set(dict.fromkeys(criterion_id for criterion_id, _ in tests))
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
                *[
                    f"- {item['criterion_id']}: {item['reason']}"
                    for item in omitted
                ],
            ]
        )
    sections.extend(
        [
            "",
            "## Notes",
            "- The assistant did not run these tests; CI should run them.",
            "- Review the tests before merging. Nothing is merged automatically.",
        ]
    )
    return "\n".join(sections)
