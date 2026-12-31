"""Generate, review, and index manual test cases from Trello tickets."""

import fcntl
import logging
import re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import requests
from langchain.agents.structured_output import StructuredOutputValidationError
from langchain_core.exceptions import LangChainException
from meilisearch.errors import MeilisearchError
from openai import OpenAIError

from backend.adapters.trello.client import TrelloClient
from backend.adapters.trello.models import BoardEvent, Card, TrelloError
from backend.api.assistant_api.agents.trello_agents import (
    LLMManualTestCaseWriter,
    LLMTestCaseDuplicateFinder,
)
from backend.api.assistant_api.core.schemas import ManualTestCase, ManualTestCaseSet
from backend.api.assistant_api.rag.hybrid import TEIError
from backend.api.assistant_api.rag.index import SearchIndex
from backend.api.assistant_api.rag.models import Chunk, ChunkKind, Retriever
from backend.api.assistant_api.store.manual_test_cases import ManualTestCaseStore
from backend.api.assistant_api.workflow.acceptance import (
    CRITERION_PATTERN,
    cases_by_criterion,
    criterion_parts,
    normalized_text,
    parse_criteria,
    ticket_id_of,
)

logger = logging.getLogger("qa_assistant.trello_test_cases")
REFINEMENT_COMPLETED_LABEL = "Refinement_Completed"
TEST_CASES_GENERATING_LABEL = "TC_Gen_In_Progress"
TEST_CASES_GENERATED_LABEL = "TC_Gen_Completed"
TEST_CASES_ERROR_LABEL = "TC_Gen_Error"
TEST_CASES_REVIEWED_LABEL = "TC_Review_Completed"
BLOCKED_LABEL = "blocked"
DUPLICATE_BATCH_SIZE = 20
SPEC_RETRIEVAL_LIMIT = 100
SPEC_REFERENCE_PATTERN = re.compile(r"§\s*(\d+(?:\.\d+)*)")
ERROR_LITERAL_PATTERN = re.compile(
    r'''\b(?:ValueError|TypeError|KeyError|RuntimeError|AssertionError|HTTPException)\s*'''
    r'''\(\s*(["'])(.*?)\1'''
)
LIMIT_MINIMUM_PATTERN = re.compile(r"\blimit\s+(?:at least|>=)\s*(\d+)", re.IGNORECASE)
LIMIT_VALUE_PATTERN = re.compile(r"\blimit\s*=\s*(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class CaseGenerationResult:
    cases: list[ManualTestCase]
    questions: list[str]
    outcome: str
    warnings: list[str]


class ManualTestCasePipeline:
    def __init__(
        self,
        store: ManualTestCaseStore,
        board: TrelloClient,
        writer: LLMManualTestCaseWriter,
        duplicate_finder: LLMTestCaseDuplicateFinder,
        retriever: Retriever,
        index: SearchIndex,
        *,
        in_progress: str,
        lock_path: Path,
    ) -> None:
        self.store = store
        self.board = board
        self.writer = writer
        self.duplicate_finder = duplicate_finder
        self.retriever = retriever
        self.index = index
        self.in_progress = in_progress
        self.lock_path = lock_path

    def enqueue(self, event: BoardEvent) -> str:
        return self.store.enqueue(event)

    def find_duplicates(self, case: ManualTestCase) -> tuple[str, list[dict[str, str]]]:
        pool_version, approved = self.store.approved_snapshot()
        proposed = case.model_dump(mode="json")
        matches: dict[str, str] = {}
        for start in range(0, len(approved), DUPLICATE_BATCH_SIZE):
            batch = approved[start:start + DUPLICATE_BATCH_SIZE]
            response = self.duplicate_finder.find({
                "proposed_case": proposed,
                "approved_cases": [
                    {"case_id": item["case_id"], **item["case"]} for item in batch
                ],
            })
            allowed_ids = {item["case_id"] for item in batch}
            for match in response.matches:
                if match.case_id not in allowed_ids:
                    raise ValueError("The duplicate checker returned an unknown approved case ID.")
                matches[match.case_id] = match.reason
        return pool_version, [
            {"case_id": case_id, "reason": matches[case_id]}
            for case_id in sorted(matches)
        ]

    def run_once(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            claimed = self.store.claim()
            if claimed is not None:
                job, state = claimed
                self._process_job(job, state)
                return True
            index_job = self.store.claim_index_job()
            if index_job is not None:
                self._index_case(index_job)
                return True
            return self._apply_label_requests()

    def _apply_label_requests(self) -> bool:
        """Mark cards whose case review is finished."""
        changed = False
        for request in self.store.label_requests():
            try:
                self._mark_reviewed(request["card_id"], request["ticket_id"])
            except (OSError, requests.RequestException, TrelloError) as exc:
                logger.error(
                    "Test case label check failed card_id=%s error_type=%s",
                    request["card_id"], type(exc).__name__,
                )
                continue
            except ValueError as exc:  # conflicting criteria on the card; a retry cannot help
                logger.error(
                    "Test case label check skipped card_id=%s error_type=%s",
                    request["card_id"], type(exc).__name__,
                )
            self.store.finish_label_request(request["card_id"])
            changed = True
        return changed

    def _mark_reviewed(self, card_id: str, ticket_id: str) -> None:
        card = self.board.card(card_id)
        status = self.store.review_status(ticket_id)
        if TEST_CASES_REVIEWED_LABEL in card.labels or status["drafts"] or status["indexing"]:
            return
        if status["failed"]:
            self.board.add_comment(
                card.id,
                f"QA Assistant: indexing failed for {', '.join(status['failed'])}. "
                "Retry it on the Test Cases page to finish the review.",
            )
            return
        criteria = parse_criteria(card.desc)
        covered = self._approved_criteria(criteria, ticket_id)
        if not covered:
            self.board.add_comment(
                card.id,
                "QA Assistant: every draft has a decision, but no acceptance criterion has an "
                "approved case. No tests will be written.",
            )
            return
        self.board.update_labels(card.id, add=(TEST_CASES_REVIEWED_LABEL,))
        if missing := [key for key in criteria if key not in covered]:
            self.board.add_comment(
                card.id,
                "QA Assistant: test case review completed. No approved case for "
                f"{', '.join(missing)}; no tests will be written for them.",
            )

    def _review_complete(self, criteria: dict[str, str], ticket_id: str) -> bool:
        """The same rule the test step uses: nothing pending and something approved."""
        status = self.store.review_status(ticket_id)
        return not any(status.values()) and bool(self._approved_criteria(criteria, ticket_id))

    def _approved_criteria(self, criteria: dict[str, str], ticket_id: str) -> dict:
        """Criteria with an approved, current case."""
        return cases_by_criterion(criteria, self.store.approved_cases_for_ticket(ticket_id))

    def _process_job(self, job: dict[str, Any], state: str) -> None:
        action_id, card_id = job["action_id"], job["card_id"]
        if state == "processing":
            try:
                card = self.board.card(card_id)
                ticket_id = ticket_id_of(card.name)
                self.store.update_job(action_id, "processing", ticket_id=ticket_id)
                if card.list_name != self.in_progress:
                    self.store.update_job(action_id, "completed")
                    logger.info("Manual test case generation skipped for stale Trello action_id=%s", action_id)
                    return
                if REFINEMENT_COMPLETED_LABEL not in card.labels:
                    comment = (
                        "QA Assistant: add the Refinement_Completed label, move this card back "
                        "to To Do, then move it to In Progress to generate test cases."
                    )
                    self.store.update_job(
                        action_id,
                        "ready_comment",
                        comment=comment,
                        generation_outcome="not_ready",
                    )
                    return
                self.board.update_labels(
                    card_id,
                    add=(TEST_CASES_GENERATING_LABEL,),
                    remove=(
                        TEST_CASES_GENERATED_LABEL,
                        TEST_CASES_REVIEWED_LABEL,
                        TEST_CASES_ERROR_LABEL,
                        BLOCKED_LABEL,
                    ),
                )
                generation = self._generate(card, ticket_id)
                self.store.save_generation(
                    action_id,
                    ticket_id,
                    generation.cases,
                    generation.questions,
                    outcome=generation.outcome,
                    warnings=generation.warnings,
                )
            except (
                ValueError,
                OSError,
                requests.RequestException,
                httpx.HTTPError,
                MeilisearchError,
                TrelloError,
                TEIError,
                LangChainException,
                StructuredOutputValidationError,
                OpenAIError,
            ) as exc:
                if isinstance(exc, StructuredOutputValidationError):
                    detail = (
                        "The model response did not match the required test case format. "
                        "No drafts were created."
                    )
                else:
                    detail = f"Generation failed with {type(exc).__name__}."
                self.store.update_job(
                    action_id,
                    "ready_comment",
                    comment=(
                        f"QA Assistant: manual test case generation failed. {detail} "
                        "Check the assistant logs, then move the card from To Do to "
                        "In Progress to retry."
                    ),
                    generation_outcome="generation_error",
                    error_type=type(exc).__name__,
                )
                try:
                    self.board.update_labels(
                        card_id,
                        add=(TEST_CASES_ERROR_LABEL,),
                        remove=(TEST_CASES_GENERATING_LABEL,),
                    )
                except (ValueError, OSError, requests.RequestException, TrelloError) as label_exc:
                    logger.error(
                        "Trello error-label update failed action_id=%s error_type=%s",
                        action_id,
                        type(label_exc).__name__,
                    )
                logger.error(
                    "Manual test case generation failed action_id=%s error_type=%s",
                    action_id,
                    type(exc).__name__,
                )
            return
        if state == "commenting":
            if (
                job.get("generation_outcome") == "generation_error"
                and self.store.newer_exists(action_id, card_id)
            ):
                self.store.update_job(action_id, "failed")
                logger.info(
                    "Manual test case comment skipped for newer action action_id=%s card_id=%s",
                    action_id,
                    card_id,
                )
                return
            try:
                self.board.add_comment(card_id, job["comment"] or "")
            except (ValueError, OSError, requests.RequestException, TrelloError) as exc:
                self.store.update_job(action_id, "uncertain", error_type=type(exc).__name__)
                logger.error(
                    "Manual test case comment delivery uncertain action_id=%s error_type=%s",
                    action_id,
                    type(exc).__name__,
                )
                return
            comment = (job["comment"] or "").lower()
            outcome = job.get("generation_outcome", "generated")
            next_state = (
                "ready_update"
                if (
                    outcome in {
                        "generated",
                        "generated_with_warnings",
                        "already_covered",
                        "no_cases",
                        "validation_failed",
                        "missing_specification",
                        "generation_error",
                    }
                    and ("manual test case" in comment or outcome != "generated")
                )
                else "completed"
            )
            self.store.update_job(action_id, next_state)
            return
        if state == "updating":
            try:
                if not self.store.newer_exists(action_id, card_id):
                    card = self.board.card(card_id)
                    if (
                        card.list_name == self.in_progress
                        and REFINEMENT_COMPLETED_LABEL in card.labels
                    ):
                        outcome = job.get("generation_outcome", "generated")
                        if outcome in {"validation_failed", "missing_specification", "generation_error"}:
                            self.board.update_labels(
                                card_id,
                                add=(TEST_CASES_ERROR_LABEL,),
                                remove=(
                                    TEST_CASES_GENERATING_LABEL,
                                    TEST_CASES_GENERATED_LABEL,
                                    TEST_CASES_REVIEWED_LABEL,
                                    BLOCKED_LABEL,
                                ),
                            )
                        elif outcome == "no_cases":
                            self.board.update_labels(
                                card_id,
                                add=(BLOCKED_LABEL,),
                                remove=(
                                    TEST_CASES_GENERATING_LABEL,
                                    TEST_CASES_GENERATED_LABEL,
                                    TEST_CASES_REVIEWED_LABEL,
                                ),
                            )
                        else:
                            # Generated is not reviewed: that label follows an approval.
                            # Earlier approvals may already satisfy it.
                            reviewed = self._review_complete(
                                parse_criteria(card.desc), job["ticket_id"]
                            )
                            self.board.update_labels(
                                card_id,
                                add=(
                                    TEST_CASES_GENERATED_LABEL,
                                    *((TEST_CASES_REVIEWED_LABEL,) if reviewed else ()),
                                ),
                                remove=(TEST_CASES_GENERATING_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL),
                            )
                    else:
                        self.board.update_labels(
                            card_id,
                            remove=(TEST_CASES_GENERATING_LABEL,),
                        )
                final_state = "failed" if job.get("generation_outcome") == "generation_error" else "completed"
                self.store.update_job(action_id, final_state)
            except (ValueError, OSError, requests.RequestException, TrelloError) as exc:
                self.store.update_job(action_id, "uncertain", error_type=type(exc).__name__)
                logger.error(
                    "Manual test case Trello update failed action_id=%s error_type=%s",
                    action_id,
                    type(exc).__name__,
                )

    def _generate(self, card: Card, ticket_id: str) -> CaseGenerationResult:
        criteria = parse_criteria(card.desc)
        if not criteria:
            return CaseGenerationResult(
                [],
                [],
                "validation_failed",
                ["No explicit acceptance criteria were found in the Trello card."],
            )
        approved_cases = self.store.approved_cases_for_ticket(ticket_id)
        covered = cases_by_criterion(criteria, approved_cases)
        target_criteria = {
            criterion_id: text
            for criterion_id, text in criteria.items()
            if criterion_id not in covered
        }
        if not target_criteria:
            return CaseGenerationResult([], [], "already_covered", [])
        query = "\n".join(
            [card.name, *(f"{criterion_id}: {text}" for criterion_id, text in target_criteria.items())]
        )
        sections = _referenced_spec_sections(card.desc)
        specification = []
        if sections:
            specification = [
                passage
                for passage in self.retriever.search(
                    query, k=SPEC_RETRIEVAL_LIMIT, kind=ChunkKind.SPEC
                )
                if _section_is_referenced(passage.chunk.section, sections)
            ]
        if not any(item.chunk.text.strip() for item in specification):
            return CaseGenerationResult(
                [],
                [],
                "missing_specification",
                ["Check the card's § reference and the indexed specification."],
            )
        context = {
            "ticket": {
                "title": card.name,
                "context": _ticket_context(card.desc),
            },
            "target_acceptance_criteria": [
                {"id": criterion_id, "text": text}
                for criterion_id, text in target_criteria.items()
            ],
            "specification_passages": [
                _passage_payload(item.chunk) for item in specification
            ],
            "approved_test_cases": [
                _approved_case_payload(item) for item in approved_cases
            ],
        }
        generated = self.writer.write(context)
        valid, warnings = _validate_generated_cases(
            generated,
            target_criteria,
            [item.chunk.text for item in specification],
        )
        if generated.cases and not valid:
            return CaseGenerationResult([], generated.questions, "validation_failed", warnings)
        if not valid:
            outcome = "no_cases"
        elif warnings:
            outcome = "generated_with_warnings"
        else:
            outcome = "generated"
        return CaseGenerationResult(valid, generated.questions, outcome, warnings)

    def _index_case(self, job: dict[str, Any]) -> None:
        case_id = job["case_id"]
        try:
            chunks = [manual_case_chunk(job)]
            self.index.prepare()
            self.index.upsert(chunks)
            self.index.retire(chunks[0].source, chunks[0].version)
            self.store.update_index_job(case_id, "indexed")
            logger.info("Approved manual test case indexed case_id=%s", case_id)
        except (ValueError, OSError, requests.RequestException, MeilisearchError, TEIError) as exc:
            self.store.update_index_job(case_id, "failed", type(exc).__name__)
            logger.error(
                "Approved manual test case indexing failed case_id=%s error_type=%s",
                case_id,
                type(exc).__name__,
            )

def manual_case_chunk(job: dict[str, Any]) -> Chunk:
    case = ManualTestCase.model_validate(job["case"])
    text = "\n".join([
        case.title,
        f"Criterion: {case.criterion}",
        f"Preconditions: {'; '.join(case.preconditions)}",
        "Steps:",
        *[f"{index}. {step}" for index, step in enumerate(case.steps, 1)],
        f"Expected: {case.expected}",
        f"Basis: {case.basis}",
    ])
    source = f"manual_test_case/{job['case_id']}"
    return Chunk(
        key=job["case_id"],
        kind=ChunkKind.TEST_CASE,
        source=source,
        version=str(job["revision"]),
        content_hash=job["content_hash"],
        heading=case.title,
        text=text,
        ticket_id=job["ticket_id"],
        ticket_platform="trello",
        test_case_id=job["case_id"],
        criterion_id=case.criterion_id,
    )


def _referenced_spec_sections(description: str) -> set[str]:
    return set(SPEC_REFERENCE_PATTERN.findall(description))


def _section_is_referenced(section: str | None, references: set[str]) -> bool:
    return section is not None and any(
        section == reference or section.startswith(f"{reference}.")
        for reference in references
    )


def _ticket_context(description: str) -> str:
    lines = []
    for line in description.splitlines():
        if any(CRITERION_PATTERN.fullmatch(part) for part in criterion_parts(line)):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _approved_case_payload(item: dict[str, Any]) -> dict[str, Any]:
    chunk = manual_case_chunk({
        "case_id": item["case_id"],
        "case": item["case"],
        "ticket_id": item["ticket_id"],
        "revision": item["revision"],
        "content_hash": item["content_hash"],
    })
    return _passage_payload(chunk)


def _basis_line(value: str) -> str:
    return re.sub(r"^[-*+]\s+", "", value.strip())


def _validate_generated_cases(
    generated: ManualTestCaseSet,
    target_criteria: dict[str, str],
    specification: list[str],
) -> tuple[list[ManualTestCase], list[str]]:
    valid: list[ManualTestCase] = []
    warnings: list[str] = []
    specification_lines = {
        _basis_line(line)
        for passage in specification
        for line in passage.splitlines()
        if line.strip()
    }
    evidence_lines = {line for line in specification_lines if not line.startswith("#")}
    source_text = "\n".join([*target_criteria.values(), *specification])
    minimum_limit = max(
        (int(value) for value in LIMIT_MINIMUM_PATTERN.findall(source_text)),
        default=None,
    )

    for case in generated.cases:
        reason = None
        criterion_id = case.criterion_id
        canonical_text = target_criteria.get(criterion_id or "")
        if canonical_text is None:
            reason = f"criterion ID {criterion_id or '(missing)'} is not an uncovered ticket AC"
        elif normalized_text(case.criterion) != normalized_text(canonical_text):
            reason = f"criterion text does not match {criterion_id}"
        else:
            basis_lines = [_basis_line(line) for line in case.basis.splitlines() if line.strip()]
            if not any(line in evidence_lines for line in basis_lines):
                reason = "basis does not quote a complete referenced specification line"
            elif any(
                line not in specification_lines
                and normalized_text(line) != normalized_text(canonical_text)
                for line in basis_lines
            ):
                reason = "basis includes text outside the ticket and referenced specification"

        if reason is None:
            for literal in ERROR_LITERAL_PATTERN.findall(
                "\n".join([case.title, case.criterion, *case.preconditions, *case.steps, case.expected])
            ):
                if literal[1] not in source_text:
                    reason = f"error message {literal[1]!r} is not stated in the sources"
                    break

        if reason is None and minimum_limit is not None:
            case_text = "\n".join([*case.preconditions, *case.steps, case.expected])
            for value in LIMIT_VALUE_PATTERN.findall(case_text):
                if int(value) < minimum_limit and not re.search(
                    r"\b(?:fail|fails|raise|raises|error|invalid)\b",
                    case.expected,
                    re.IGNORECASE,
                ):
                    reason = (
                        f"limit={value} is below the specified minimum {minimum_limit} "
                        "but the expected result is not a failure"
                    )
                    break

        if reason is None:
            valid.append(case)
        else:
            warnings.append(f"{case.title[:100]} [{criterion_id or 'no criterion'}]: {reason}")

    valid_criteria = {case.criterion_id for case in valid}
    for criterion_id in target_criteria.keys() - valid_criteria:
        if not any(criterion_id in warning for warning in warnings):
            warnings.append(f"No valid case was generated for {criterion_id}.")
    return valid, warnings


def _passage_payload(chunk: Chunk) -> dict[str, Any]:
    return {
        "kind": chunk.kind.value,
        "source": chunk.source,
        "heading": chunk.heading,
        "section": chunk.section,
        "ticket_id": chunk.ticket_id,
        "criterion_id": chunk.criterion_id,
        "text": chunk.text,
    }


class TrelloTestCaseWorker:
    def __init__(self, pipeline: ManualTestCasePipeline, store: ManualTestCaseStore):
        self._pipeline = pipeline
        self._store = store
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._store.recover()
        self._thread = threading.Thread(target=self._run, name="trello-test-cases", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if not self._pipeline.run_once():
                    self._stop.wait(1)
            except (sqlite3.Error, OSError, ValueError, requests.RequestException, MeilisearchError) as exc:
                logger.error("Trello test case worker failed error_type=%s", type(exc).__name__)
                self._stop.wait(1)
