import sqlite3
from pathlib import Path

import pytest
import requests
from langchain.agents.structured_output import StructuredOutputValidationError
from langchain_core.messages import AIMessage

from backend.adapters.trello.client import MemoryBoard
from backend.adapters.trello.models import BoardEvent, Card, TrelloError
from backend.api.assistant_api.core.schemas import (
    DuplicateCaseMatches,
    ManualTestCase,
    ManualTestCaseSet,
)
from backend.api.assistant_api.rag.models import Chunk, ChunkKind, Passage
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.manual_test_cases import ManualTestCaseStore
from backend.api.assistant_api.workflow.trello_test_cases import (
    parse_criteria,
    BLOCKED_LABEL,
    ManualTestCasePipeline,
    TEST_CASES_ERROR_LABEL,
    TEST_CASES_GENERATING_LABEL,
    TEST_CASES_GENERATED_LABEL,
    TEST_CASES_REVIEWED_LABEL,
    _validate_generated_cases,
)


AC107_1 = "An invalid month or a limit under 100 fails before anything is downloaded."
AC107_2 = "Ingesting the same source twice does not duplicate valid or quarantined rows."
AC107_3 = "Quarantined rows are stored with their reason."
SPEC_LINE = "- month must be 1 to 12 and limit at least 100."


def case_for(
    criterion_id,
    criterion,
    *,
    title="Manual ingestion check",
    preconditions=None,
    steps=None,
    expected="The requirement is met.",
    basis=SPEC_LINE,
):
    return ManualTestCase(
        title=title,
        level="integration",
        criterion_id=criterion_id,
        criterion=criterion,
        preconditions=preconditions or ["A temporary SQLite database is configured."],
        steps=steps or ["Ingest the same source twice."],
        expected=expected,
        basis=basis,
    )


def case():
    return case_for("AC-107-2", AC107_2, title="Same source is ingested once",
                    expected="Only one copy of each row remains stored.")


class FakeRetriever:
    def __init__(self, specification=None):
        self.calls = []
        self.specification = specification if specification is not None else [Passage(chunk=Chunk(
            key="spec-3",
            kind=ChunkKind.SPEC,
            source="docs/spec.md",
            version="1",
            content_hash="hash",
            section="3",
            text=SPEC_LINE,
        ))]

    def search(self, query, *, k=5, kind=None, filters=None):
        self.calls.append((query, kind))
        return self.specification if kind == ChunkKind.SPEC else []


class FakeIndex:
    def __init__(self):
        self.chunks = []

    def prepare(self):
        pass

    def upsert(self, chunks):
        self.chunks.extend(chunks)

    def retire(self, source, keep_version):
        return 0


class FakeWriter:
    def __init__(self, result=None):
        self.data = None
        self.result = result or ManualTestCaseSet(cases=[case()], questions=[])

    def write(self, data):
        self.data = data
        return self.result


class FakeDuplicateFinder:
    def find(self, data):
        return DuplicateCaseMatches(matches=[])


def make_pipeline(
    tmp_path: Path,
    board: MemoryBoard,
    writer: FakeWriter,
    retriever: FakeRetriever | None = None,
):
    database = Database(tmp_path / "workflow.sqlite3")
    store = ManualTestCaseStore(database)
    retriever = retriever or FakeRetriever()
    index = FakeIndex()
    pipeline = ManualTestCasePipeline(
        store,
        board,
        writer,
        FakeDuplicateFinder(),
        retriever,
        index,
        in_progress="In Progress",
        lock_path=tmp_path / "test-cases.lock",
    )
    return pipeline, store, retriever, index


def approve_case(store, approved_case, *, action_id, card_id, ticket_id):
    store.enqueue(BoardEvent(action_id, "card_moved", card_id, "qa"))
    store.update_job(action_id, "processing")
    store.save_generation(action_id, ticket_id, [approved_case], [])
    draft = next(
        item for item in store.list_cases("draft")
        if item["source_action_id"] == action_id
    )
    version, _ = store.approved_snapshot()
    store.record_duplicate_review(
        draft["case_id"], "qa", draft["revision"], version, []
    )
    store.approve(draft["case_id"], "qa", draft["revision"], version)
    store.update_index_job(draft["case_id"], "indexed")
    store.update_job(action_id, "completed")
    return draft


FULL_TX107_DESCRIPTION = (
    "### Acceptance criteria\n"
    f"- AC-107-1: {AC107_1}\n"
    f"- AC-107-2: {AC107_2}\n"
    f"- AC-107-3: {AC107_3}\n"
    "### Reference\n- §3 Ingestion"
)


def test_trello_transition_generates_stored_cases_and_only_a_summary_comment(tmp_path):
    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL, "Review_Error",
    ))
    card = Card(
        id="card-1",
        name="TX-107: Safe ingestion",
        desc=(
            "### Acceptance criteria\n"
            "- AC-107-2: Ingesting the same source twice does not duplicate valid or quarantined rows.\n"
            "### Reference\n- §3 Ingestion"
        ),
        list_name="In Progress",
        labels=("Refinement_Completed", TEST_CASES_ERROR_LABEL, "Review_Error"),
        attachments=(),
    )
    board.add_card(card)
    writer = FakeWriter()
    pipeline, store, retriever, _ = make_pipeline(tmp_path, board, writer)
    pipeline.enqueue(BoardEvent("action-1", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    assert pipeline.run_once() is True
    assert pipeline.run_once() is True

    drafts = store.list_cases("draft")
    assert len(drafts) == 1 and drafts[0]["ticket_id"] == "TX-107"
    assert "pull request" not in writer.data["ticket"]
    assert [kind for _, kind in retriever.calls] == [ChunkKind.SPEC]
    assert writer.data["target_acceptance_criteria"] == [{
        "id": "AC-107-2",
        "text": "Ingesting the same source twice does not duplicate valid or quarantined rows.",
    }]
    assert len(board.comments) == 1
    assert "1 manual test case" in board.comments[0][1]
    assert board.card(card.id).desc == card.desc
    assert TEST_CASES_ERROR_LABEL not in board.card(card.id).labels
    assert "Review_Error" in board.card(card.id).labels
    assert TEST_CASES_GENERATED_LABEL in board.card(card.id).labels
    assert TEST_CASES_REVIEWED_LABEL not in board.card(card.id).labels

    pool_version, _ = store.approved_snapshot()
    store.record_duplicate_review(
        drafts[0]["case_id"], "qa", drafts[0]["revision"], pool_version, []
    )
    store.approve(drafts[0]["case_id"], "qa", drafts[0]["revision"], pool_version)
    while pipeline.run_once():
        pass

    assert TEST_CASES_REVIEWED_LABEL in board.card(card.id).labels
    assert len(board.comments) == 1  # nothing is missing, so there is nothing to add


def test_a_finished_review_names_the_criteria_without_a_case_once(tmp_path):
    board = MemoryBoard(labels=(TEST_CASES_GENERATED_LABEL, TEST_CASES_REVIEWED_LABEL))
    card = Card(
        id="card-107", name="TX-107: Ingestion", desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    board.add_card(card)
    pipeline, store, _, _ = make_pipeline(tmp_path, board, FakeWriter())
    approve_case(
        store, case_for("AC-107-1", AC107_1),
        action_id="approved-1", card_id=card.id, ticket_id="TX-107",
    )

    while pipeline.run_once():
        pass
    pipeline._mark_reviewed(card.id, "TX-107")

    assert TEST_CASES_REVIEWED_LABEL in board.card(card.id).labels
    assert [text for _, text in board.comments] == [
        "QA Assistant: test case review completed. No approved case for "
        "AC-107-2, AC-107-3; no tests will be written for them."
    ]


def test_rerun_with_every_criterion_approved_creates_no_new_drafts(tmp_path):
    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    card = Card(
        id="card-107",
        name="TX-107: Ingestion",
        desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress",
        labels=("Refinement_Completed",),
        attachments=(),
    )
    board.add_card(card)
    writer = FakeWriter()
    pipeline, store, _, _ = make_pipeline(tmp_path, board, writer)
    for number, criterion in enumerate((AC107_1, AC107_2, AC107_3), start=1):
        approve_case(
            store,
            case_for(f"AC-107-{number}", criterion),
            action_id=f"approved-{number}",
            card_id=card.id,
            ticket_id="TX-107",
        )
    pipeline.enqueue(BoardEvent("rerun-107", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    assert pipeline.run_once() is True
    assert pipeline.run_once() is True

    assert writer.data is None
    assert store.list_cases("draft") == []
    generation = store.list_generations()[0]
    assert generation["generation_outcome"] == "already_covered"
    assert generation["case_count"] == 0
    assert "already cover all acceptance criteria" in board.comments[-1][1]
    assert TEST_CASES_GENERATED_LABEL in board.card(card.id).labels
    assert TEST_CASES_REVIEWED_LABEL in board.card(card.id).labels
    assert BLOCKED_LABEL not in board.card(card.id).labels


def test_generation_uses_linked_approved_cases_and_only_referenced_spec(tmp_path):
    board = MemoryBoard()
    card = Card(
        id="card-107",
        name="TX-107: Ingestion",
        desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress",
        labels=("Refinement_Completed",),
        attachments=(),
    )
    board.add_card(card)
    irrelevant = Passage(chunk=Chunk(
        key="spec-2",
        kind=ChunkKind.SPEC,
        source="docs/spec.md",
        version="1",
        content_hash="hash-2",
        section="2",
        text="- More than 20% invalid rows fails preparation.",
    ))
    relevant = Passage(chunk=Chunk(
        key="spec-3",
        kind=ChunkKind.SPEC,
        source="docs/spec.md",
        version="1",
        content_hash="hash-3",
        section="3",
        text="- month must be 1 to 12 and limit at least 100.",
    ))
    retriever = FakeRetriever([irrelevant, relevant])
    writer = FakeWriter()
    pipeline, store, _, _ = make_pipeline(tmp_path, board, writer, retriever)
    linked = approve_case(
        store,
        case_for("AC-106-3", AC107_1),
        action_id="approved-linked",
        card_id="card-106",
        ticket_id="TX-106",
    )
    with store._database.transaction(write=True) as db:
        db.execute(
            "INSERT INTO manual_test_case_links "
            "(case_id, ticket_id, card_id, linked_by, created_at) VALUES (?, ?, ?, ?, ?)",
            (linked["case_id"], "TX-107", card.id, "qa", "2026-12-28T00:00:00+00:00"),
        )

    result = pipeline._generate(card, "TX-107")

    assert [item["id"] for item in writer.data["target_acceptance_criteria"]] == [
        "AC-107-2", "AC-107-3",
    ]
    assert [item["section"] for item in writer.data["specification_passages"]] == ["3"]
    assert [item["source"] for item in writer.data["approved_test_cases"]] == [
        f"manual_test_case/{linked['case_id']}",
    ]
    assert result.outcome == "generated_with_warnings"
    assert any("No valid case was generated for AC-107-3" in item for item in result.warnings)
    assert result.cases == [case()]


def test_generated_cases_with_bad_criteria_or_unsupported_details_are_excluded(tmp_path):
    board = MemoryBoard()
    card = Card(
        id="card-107",
        name="TX-107: Ingestion",
        desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress",
        labels=("Refinement_Completed",),
        attachments=(),
    )
    board.add_card(card)
    valid = case_for(
        "AC-107-1",
        AC107_1,
        title="Validate inputs before download",
        preconditions=["month=13 and limit=200"],
        expected="Ingestion raises ValueError before downloading.",
    )
    wrong_criterion = case_for(
        "AC-107-1",
        "If more than 20% of rows are quarantined, ingestion fails with ValueError",
        title="Validate quarantine threshold",
    )
    unsupported_message = case_for(
        "AC-107-1",
        AC107_1,
        title="Use an unsupported error message",
        expected='ValueError("Quarantine threshold exceeded")',
    )
    unsupported_limit = case_for(
        "AC-107-2",
        AC107_2,
        title="Store rows from an invalid limit",
        preconditions=["Use limit=50."],
        steps=["Ingest the source and inspect the stored rows."],
        expected="The source key is stored with every row.",
    )
    writer = FakeWriter(ManualTestCaseSet(
        cases=[valid, wrong_criterion, unsupported_message, unsupported_limit],
        questions=[],
    ))
    retriever = FakeRetriever()
    pipeline, _, _, _ = make_pipeline(tmp_path, board, writer, retriever)

    result = pipeline._generate(card, "TX-107")

    assert result.cases == [valid]
    assert result.outcome == "generated_with_warnings"
    assert len(result.warnings) == 4
    assert any("criterion text does not match" in warning for warning in result.warnings)
    assert any("Quarantine threshold exceeded" in warning for warning in result.warnings)
    assert any("limit=50 is below" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    ("basis", "is_valid"),
    [
        (SPEC_LINE, True),
        (f"{AC107_1}\n{SPEC_LINE}", True),
        (AC107_1, False),
        ("month must be 1 to 12 and limit at least 100.", True),
        ("* month must be 1 to 12 and limit at least 100.", True),
        ("- Month must be 1 to 12 and limit at least 100.", False),
        ("- month must be 1 to 12 and limit  at least 100.", False),
        ("- month must be 1 to 12", False),
        (f"{SPEC_LINE}\nUnsupported statement.", False),
    ],
)
def test_basis_requires_a_verbatim_specification_line(basis, is_valid):
    proposed = case_for("AC-107-1", AC107_1, basis=basis)

    valid, warnings = _validate_generated_cases(
        ManualTestCaseSet(cases=[proposed], questions=[]),
        {"AC-107-1": AC107_1},
        [f"## 3. Ingestion\n\n{SPEC_LINE}"],
    )

    assert bool(valid) is is_valid
    assert bool(warnings) is not is_valid


def test_tx108_case_accepts_exact_spec_quote_without_repeating_criterion():
    criterion = "The champion alias moves only after the model and its artifacts are stored."
    spec_line = "- The `champion` alias moves only after the model and its artifacts are stored."
    proposed = case_for("AC-108-4", criterion, basis=spec_line)

    valid, warnings = _validate_generated_cases(
        ManualTestCaseSet(cases=[proposed], questions=[]),
        {"AC-108-4": criterion},
        [f"## 4. Training and promotion\n\n{spec_line}"],
    )

    assert valid == [proposed]
    assert warnings == []


@pytest.mark.parametrize(
    ("criterion_id", "criterion", "spec_line"),
    [
        (
            "AC-108-2",
            "The candidate is promoted only if there is no champion or if its error is strictly lower; a tie keeps the champion.",
            "- `should_promote(candidate_rmse, champion_rmse)` is true when there is no champion (`None`) or when the candidate RMSE is strictly lower. A tie keeps the champion.",
        ),
        (
            "AC-108-3",
            "Every candidate is registered as a new version, promoted or not, with its metrics, parameters and training sample.",
            "- Every candidate is registered as a new version of `NYC_Taxi_Fare_Model`, promoted or not.",
        ),
        (
            "AC-108-4",
            "The champion alias moves only after the model and its artifacts are stored.",
            "- The `champion` alias moves only after the model and its artifacts are stored.",
        ),
    ],
)
def test_tx108_quotes_without_markdown_bullets_are_accepted(criterion_id, criterion, spec_line):
    proposed = case_for(criterion_id, criterion, basis=spec_line.removeprefix("- "))

    valid, warnings = _validate_generated_cases(
        ManualTestCaseSet(cases=[proposed], questions=[]),
        {criterion_id: criterion},
        [spec_line],
    )

    assert valid == [proposed]
    assert warnings == []


def test_tx108_reported_basis_quotes_accept_all_five_cases(tmp_path):
    criteria = {
        "AC-108-1": "Candidate and champion are scored on the same validation data.",
        "AC-108-2": "The candidate is promoted only if there is no champion or if its error is strictly lower; a tie keeps the champion.",
        "AC-108-3": "Every candidate is registered as a new version, promoted or not, with its metrics, parameters and training sample.",
        "AC-108-4": "The champion alias moves only after the model and its artifacts are stored.",
    }
    spec_lines = [
        "- The candidate and the current champion are scored on the same validation split (RMSE).",
        "- `should_promote(candidate_rmse, champion_rmse)` is true when there is no champion (`None`) or when the candidate RMSE is strictly lower. A tie keeps the champion.",
        "- Every candidate is registered as a new version of `NYC_Taxi_Fare_Model`, promoted or not.",
        "- The `champion` alias moves only after the model and its artifacts are stored.",
    ]
    proposed = [
        case_for("AC-108-1", criteria["AC-108-1"], basis=spec_lines[0]),
        case_for("AC-108-2", criteria["AC-108-2"], basis=spec_lines[1][2:]),
        case_for("AC-108-2", criteria["AC-108-2"], basis=spec_lines[1][2:]),
        case_for("AC-108-3", criteria["AC-108-3"], basis=spec_lines[2][2:]),
        case_for("AC-108-4", criteria["AC-108-4"], basis=spec_lines[3][2:]),
    ]
    passage = Passage(chunk=Chunk(
        key="spec-4", kind=ChunkKind.SPEC, source="docs/FUNCTIONAL_SPEC.md",
        version="1", content_hash="hash", section="4", text="\n".join(spec_lines),
    ))
    card = Card(
        id="card-108", name="TX-108: Training and promotion",
        desc="\n".join(
            ["### Acceptance criteria", *[f"- {key}: {value}" for key, value in criteria.items()],
             "### Reference", "- §4 Training and promotion"]
        ),
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    writer = FakeWriter(ManualTestCaseSet(cases=proposed, questions=[]))
    pipeline, _, _, _ = make_pipeline(tmp_path, MemoryBoard(), writer, FakeRetriever([passage]))

    result = pipeline._generate(card, "TX-108")

    assert result.outcome == "generated"
    assert result.cases == proposed
    assert result.warnings == []


@pytest.mark.parametrize("with_reference", [True, False])
def test_missing_specification_is_commented_and_sets_generation_error(tmp_path, with_reference):
    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    description = FULL_TX107_DESCRIPTION if with_reference else FULL_TX107_DESCRIPTION.split(
        "### Reference"
    )[0]
    card = Card(
        id="card-107", name="TX-107: Ingestion", desc=description,
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    board.add_card(card)
    writer = FakeWriter()
    pipeline, store, _, _ = make_pipeline(tmp_path, board, writer, FakeRetriever([]))
    pipeline.enqueue(BoardEvent("missing-spec", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    assert pipeline.run_once() is True
    assert pipeline.run_once() is True

    assert writer.data is None
    assert store.list_cases("draft") == []
    assert store.list_generations()[0]["generation_outcome"] == "missing_specification"
    assert "no referenced specification passages were available" in board.comments[0][1]
    assert "Check the card's § reference and the indexed specification." in board.comments[0][1]
    assert TEST_CASES_ERROR_LABEL in board.card(card.id).labels
    assert TEST_CASES_GENERATING_LABEL not in board.card(card.id).labels


def test_no_valid_generated_cases_are_reported_as_validation_failure(tmp_path):
    board = MemoryBoard()
    card = Card(
        id="card-107",
        name="TX-107: Ingestion",
        desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress",
        labels=("Refinement_Completed",),
        attachments=(),
    )
    board.add_card(card)
    invalid = case_for(
        "AC-106-3",
        "More than 20% invalid rows fails the preparation.",
        title="Out-of-ticket case",
    )
    writer = FakeWriter(ManualTestCaseSet(cases=[invalid], questions=[]))
    pipeline, _, _, _ = make_pipeline(tmp_path, board, writer)

    result = pipeline._generate(card, "TX-107")

    assert result.cases == []
    assert result.outcome == "validation_failed"
    assert result.warnings


def test_validation_failure_is_commented_and_sets_generation_error(tmp_path):
    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL, "Review_Error",
    ))
    card = Card(
        id="card-107",
        name="TX-107: Ingestion",
        desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress",
        labels=("Refinement_Completed", "Review_Error"),
        attachments=(),
    )
    board.add_card(card)
    writer = FakeWriter(ManualTestCaseSet(
        cases=[case_for("AC-106-3", "More than 20% invalid rows fails preparation.")],
        questions=[],
    ))
    pipeline, store, _, _ = make_pipeline(tmp_path, board, writer)
    pipeline.enqueue(BoardEvent("invalid-action", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    assert pipeline.run_once() is True
    assert pipeline.run_once() is True

    assert store.list_cases("draft") == []
    assert store.list_generations()[0]["generation_outcome"] == "validation_failed"
    assert "manual test case generation failed ticket-scope validation" in board.comments[0][1]
    assert TEST_CASES_ERROR_LABEL in board.card(card.id).labels
    assert "Review_Error" in board.card(card.id).labels
    assert TEST_CASES_GENERATED_LABEL not in board.card(card.id).labels
    assert BLOCKED_LABEL not in board.card(card.id).labels


def test_rejected_candidate_is_reported_and_valid_draft_is_kept(tmp_path):
    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    card = Card(
        id="card-107", name="TX-107: Ingestion", desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    board.add_card(card)
    valid = case_for("AC-107-2", AC107_2, title="Valid case")
    invalid = case_for("AC-107-3", AC107_3, title="Invalid case", basis="Unsupported source.")
    writer = FakeWriter(ManualTestCaseSet(
        cases=[valid, invalid], questions=["Clarify the rejected case."],
    ))
    pipeline, store, _, _ = make_pipeline(tmp_path, board, writer)
    store.enqueue(BoardEvent("existing", "card_moved", "other-card", "qa"))
    store.update_job("existing", "processing")
    store.save_generation("existing", "TX-106", [valid], [])
    store.update_job("existing", "completed")
    pipeline.enqueue(BoardEvent("partial", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    assert pipeline.run_once() is True
    assert pipeline.run_once() is True

    drafts = store.list_cases("draft")
    assert {draft["source_action_id"] for draft in drafts} == {"existing", "partial"}
    saved = next(draft for draft in drafts if draft["source_action_id"] == "partial")
    assert saved["case"] == valid.model_dump(mode="json")
    generation = next(job for job in store.list_generations() if job["action_id"] == "partial")
    assert generation["generation_outcome"] == "generated_with_warnings"
    assert generation["case_count"] == 1
    assert generation["questions"] == ["Clarify the rejected case."]
    assert "1 manual test case" in board.comments[0][1]
    assert "Invalid case" in board.comments[0][1]
    assert "AC-107-1" in board.comments[0][1]
    assert "AC-107-3" in board.comments[0][1]
    assert "basis does not quote" in board.comments[0][1]
    assert TEST_CASES_ERROR_LABEL not in board.card(card.id).labels
    assert TEST_CASES_GENERATING_LABEL not in board.card(card.id).labels


def test_generation_exception_sets_generation_error_without_removing_review_error(tmp_path):
    class FailingWriter(FakeWriter):
        def write(self, data):
            raise ValueError("generation failed")

    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL, "Review_Error",
    ))
    card = Card(
        id="card-107", name="TX-107: Ingestion", desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress", labels=("Refinement_Completed", "Review_Error"), attachments=(),
    )
    board.add_card(card)
    pipeline, store, _, _ = make_pipeline(tmp_path, board, FailingWriter())
    pipeline.enqueue(BoardEvent("failed-action", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    assert store.list_generations()[0]["state"] == "ready_comment"
    assert TEST_CASES_ERROR_LABEL in board.card(card.id).labels
    assert "Review_Error" in board.card(card.id).labels
    assert TEST_CASES_GENERATING_LABEL not in board.card(card.id).labels


@pytest.mark.parametrize("comment_fails", [False, True])
def test_invalid_model_output_is_commented_or_marked_uncertain(tmp_path, monkeypatch, comment_fails):
    class InvalidOutputWriter(FakeWriter):
        def write(self, data):
            raise StructuredOutputValidationError(
                "ManualTestCaseSet", ValueError("private response"), AIMessage(content="private output"),
            )

    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    card = Card(
        id="card-108", name="TX-108: Training", desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    board.add_card(card)
    if comment_fails:
        def fail_comment(card_id, text):
            raise TrelloError("delivery uncertain")
        monkeypatch.setattr(board, "add_comment", fail_comment)
    pipeline, store, _, _ = make_pipeline(tmp_path, board, InvalidOutputWriter())
    pipeline.enqueue(BoardEvent("invalid-output", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    assert TEST_CASES_ERROR_LABEL in board.card(card.id).labels
    assert pipeline.run_once() is True
    if not comment_fails:
        assert pipeline.run_once() is True
    store.recover()

    generation = store.list_generations()[0]
    assert generation["state"] == ("uncertain" if comment_fails else "failed")
    assert store.list_cases("draft") == []
    assert "model response did not match the required test case format" in generation["comment"]
    assert "private" not in generation["comment"]
    assert len(board.comments) == (0 if comment_fails else 1)
    assert pipeline.run_once() is False


@pytest.mark.parametrize("error", [ValueError("private detail"), requests.ConnectionError("private detail")])
@pytest.mark.parametrize("comment_fails", [False, True])
def test_generation_error_is_commented_or_marked_uncertain(tmp_path, monkeypatch, error, comment_fails):
    class FailingWriter(FakeWriter):
        def write(self, data):
            raise error

    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    card = Card(
        id="card-108", name="TX-108: Training", desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    board.add_card(card)
    if comment_fails:
        def fail_comment(card_id, text):
            raise TrelloError("delivery uncertain")
        monkeypatch.setattr(board, "add_comment", fail_comment)
    pipeline, store, _, _ = make_pipeline(tmp_path, board, FailingWriter())
    pipeline.enqueue(BoardEvent("failed-output", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    generation = store.list_generations()[0]
    assert generation["state"] == "ready_comment"
    assert generation["error_type"] == type(error).__name__
    assert TEST_CASES_ERROR_LABEL in board.card(card.id).labels
    assert pipeline.run_once() is True
    if not comment_fails:
        assert pipeline.run_once() is True
    store.recover()

    generation = store.list_generations()[0]
    assert generation["state"] == ("uncertain" if comment_fails else "failed")
    assert generation["generation_outcome"] == "generation_error"
    assert f"Generation failed with {type(error).__name__}." in generation["comment"]
    assert "private detail" not in generation["comment"]
    assert "No drafts were created" not in generation["comment"]
    assert store.list_cases("draft") == []
    assert len(board.comments) == (0 if comment_fails else 1)
    assert pipeline.run_once() is False


def test_stale_generation_error_comment_is_skipped_when_newer_job_exists(tmp_path):
    class FailingWriter(FakeWriter):
        def write(self, data):
            raise ValueError("private detail")

    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    card = Card(
        id="card-108", name="TX-108: Training", desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    board.add_card(card)
    pipeline, store, _, _ = make_pipeline(tmp_path, board, FailingWriter())
    pipeline.enqueue(BoardEvent("older-action", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    assert store.list_generations()[0]["state"] == "ready_comment"
    assert store.list_generations()[0]["error_type"] == "ValueError"

    pipeline.enqueue(BoardEvent("newer-action", "card_moved", card.id, "qa", "To Do", "In Progress"))
    assert pipeline.run_once() is True

    older_generation = next(
        item for item in store.list_generations() if item["action_id"] == "older-action"
    )
    assert older_generation["state"] == "failed"
    assert board.comments == []


def test_success_comment_is_delivered_even_if_newer_job_exists(tmp_path):
    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    card = Card(
        id="card-108", name="TX-108: Training", desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    board.add_card(card)
    pipeline, store, _, _ = make_pipeline(tmp_path, board, FakeWriter())
    pipeline.enqueue(BoardEvent("older-action", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    pipeline.enqueue(BoardEvent("newer-action", "card_moved", card.id, "qa", "To Do", "In Progress"))
    assert pipeline.run_once() is True

    assert len(board.comments) == 1
    assert "ready for QA review" in board.comments[0][1]
    assert next(item for item in store.list_generations() if item["action_id"] == "older-action")[
        "state"
    ] == "ready_update"
    assert pipeline.run_once() is True
    assert TEST_CASES_GENERATED_LABEL not in board.card(card.id).labels


def test_card_read_error_is_commented_after_trello_recovers(tmp_path, monkeypatch):
    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    card = Card(
        id="card-108", name="TX-108: Training", desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    board.add_card(card)
    read_card = board.card
    calls = 0

    def fail_first_read(card_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TrelloError("private detail")
        return read_card(card_id)

    monkeypatch.setattr(board, "card", fail_first_read)
    pipeline, store, _, _ = make_pipeline(tmp_path, board, FakeWriter())
    pipeline.enqueue(BoardEvent("failed-read", "card_moved", card.id, "qa", "To Do", "In Progress"))

    assert pipeline.run_once() is True
    assert pipeline.run_once() is True
    assert pipeline.run_once() is True
    assert store.list_generations()[0]["state"] == "failed"
    assert "Generation failed with TrelloError." in board.comments[0][1]
    assert "private detail" not in board.comments[0][1]
    assert TEST_CASES_ERROR_LABEL in board.card(card.id).labels


def test_missing_human_approved_label_skips_generation(tmp_path):
    board = MemoryBoard(labels=(
        TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    board.add_card(Card(
        id="card-2",
        name="TX-108: Another ticket",
        desc="Ticket description.",
        list_name="In Progress",
        labels=(),
        attachments=(),
    ))
    writer = FakeWriter()
    pipeline, store, _, _ = make_pipeline(tmp_path, board, writer)
    pipeline.enqueue(BoardEvent("action-2", "card_moved", "card-2", "qa", "To Do", "In Progress"))

    pipeline.run_once()
    pipeline.run_once()

    assert store.list_cases("draft") == []
    assert writer.data is None
    assert len(board.comments) == 1
    assert "Refinement_Completed" in board.comments[0][1]


def test_questions_without_cases_are_available_in_generation_history(tmp_path):
    board = MemoryBoard(labels=(
        "Refinement_Completed", TEST_CASES_GENERATING_LABEL, TEST_CASES_GENERATED_LABEL,
        TEST_CASES_REVIEWED_LABEL, TEST_CASES_ERROR_LABEL, BLOCKED_LABEL,
    ))
    board.add_card(Card(
        id="card-4",
        name="TX-110: Ambiguous response time",
        desc=(
            "### Acceptance criteria\n"
            "- AC-110-1: The API responds quickly.\n"
            "### Reference\n- §3"
        ),
        list_name="In Progress",
        labels=("Refinement_Completed",),
        attachments=(),
    ))
    writer = FakeWriter(ManualTestCaseSet(
        cases=[], questions=["What response time is required?"]
    ))
    pipeline, store, _, _ = make_pipeline(tmp_path, board, writer)
    pipeline.enqueue(BoardEvent("action-4", "card_moved", "card-4", "qa", "To Do", "In Progress"))

    pipeline.run_once()
    pipeline.run_once()
    pipeline.run_once()

    generation = store.list_generations()[0]
    assert generation["case_count"] == 0
    assert generation["questions"] == ["What response time is required?"]
    assert "no manual test cases" in board.comments[0][1]
    assert TEST_CASES_GENERATED_LABEL not in board.card("card-4").labels
    assert BLOCKED_LABEL in board.card("card-4").labels


def test_approval_indexes_a_searchable_test_case_chunk(tmp_path):
    board = MemoryBoard()
    writer = FakeWriter()
    pipeline, store, _, index = make_pipeline(tmp_path, board, writer)
    event = BoardEvent("action-3", "card_moved", "card-3", "qa")
    store.enqueue(event)
    store.update_job(event.action_id, "processing")
    store.save_generation(event.action_id, "TX-109", [case()], [])
    store.update_job(event.action_id, "completed")
    draft = store.list_cases("draft")[0]
    pool_version, _ = store.approved_snapshot()
    store.record_duplicate_review(
        draft["case_id"], "qa", draft["revision"], pool_version, []
    )
    store.approve(draft["case_id"], "qa", draft["revision"], pool_version)

    assert pipeline.run_once() is True

    assert len(index.chunks) == 1
    assert index.chunks[0].kind == ChunkKind.TEST_CASE
    assert index.chunks[0].test_case_id == draft["case_id"]
    assert store.get_case(draft["case_id"])["index_state"] == "indexed"


@pytest.mark.parametrize("basis,accepted", [
    ("- month must be 1 to 12.", True),
    ("- month must be 1 to 12.\n- something the sources never say", False),
])
def test_a_basis_quoting_only_the_specification_is_preserved(basis, accepted):
    generated = ManualTestCaseSet(cases=[ManualTestCase(
        title="Month bounds", level="integration", criterion_id="AC-107-1", criterion=AC107_1,
        preconditions=[], steps=["Call ingest with month 13"], expected="The run fails.",
        basis=basis,
    )], questions=[])

    cases, warnings = _validate_generated_cases(
        generated, {"AC-107-1": AC107_1}, ["- month must be 1 to 12."]
    )

    assert bool(cases) is accepted and bool(warnings) is not accepted
    if accepted:
        assert cases[0].basis == basis


@pytest.mark.parametrize(("basis", "accepted"), [
    ("## 3. Ingestion", False),
    ("## 3. Ingestion\n- month must be 1 to 12.", True),
])
def test_a_specification_heading_alone_is_not_evidence(basis, accepted):
    generated = ManualTestCaseSet(cases=[ManualTestCase(
        title="Month bounds", level="integration", criterion_id="AC-107-1", criterion=AC107_1,
        preconditions=[], steps=["Call ingest with month 13"], expected="The run fails.",
        basis=basis,
    )], questions=[])

    cases, warnings = _validate_generated_cases(
        generated, {"AC-107-1": AC107_1}, ["## 3. Ingestion\n- month must be 1 to 12."]
    )

    assert bool(cases) is accepted and bool(warnings) is not accepted


def review_setup(tmp_path, *cases):
    """A card in progress with one stored draft per case."""
    board = MemoryBoard(labels=(TEST_CASES_GENERATED_LABEL, TEST_CASES_REVIEWED_LABEL))
    card = Card(
        id="card-107", name="TX-107: Ingestion", desc=FULL_TX107_DESCRIPTION,
        list_name="In Progress", labels=("Refinement_Completed",), attachments=(),
    )
    board.add_card(card)
    pipeline, store, _, index = make_pipeline(tmp_path, board, FakeWriter())
    store.enqueue(BoardEvent("drafts", "card_moved", card.id, "qa"))
    store.update_job("drafts", "processing")
    store.save_generation("drafts", "TX-107", list(cases), [])
    store.update_job("drafts", "completed")
    drafts = sorted(store.list_cases("draft"), key=lambda item: item["case_id"])
    return board, card, pipeline, store, index, drafts


def drain(pipeline):
    while pipeline.run_once():
        pass


def decide(store, draft, action="approve"):
    getattr(store, action)(draft["case_id"], "qa", draft["revision"])


def test_review_is_complete_only_when_every_draft_has_a_decision(tmp_path):
    board, card, pipeline, store, _, drafts = review_setup(
        tmp_path,
        case_for("AC-107-1", AC107_1, title="Invalid month"),
        case_for("AC-107-1", AC107_1, title="Limit under 100"),
        case_for("AC-107-2", AC107_2, title="Ingest twice"),
    )

    for draft in drafts[:2]:
        decide(store, draft)
        drain(pipeline)
        assert TEST_CASES_REVIEWED_LABEL not in board.card(card.id).labels
        assert board.comments == []

    decide(store, drafts[2], "reject")
    drain(pipeline)

    assert TEST_CASES_REVIEWED_LABEL in board.card(card.id).labels
    assert [item["case_id"] for item in store.list_cases("rejected")] == [drafts[2]["case_id"]]
    assert [text for _, text in board.comments] == [
        "QA Assistant: test case review completed. No approved case for "
        "AC-107-2, AC-107-3; no tests will be written for them."
    ]


def test_review_waits_for_indexing_and_reports_a_failure(tmp_path):
    board, card, pipeline, store, index, drafts = review_setup(
        tmp_path, case_for("AC-107-1", AC107_1),
    )

    def broken(chunks):
        raise OSError("search is down")

    working, index.upsert = index.upsert, broken
    decide(store, drafts[0])
    drain(pipeline)

    assert TEST_CASES_REVIEWED_LABEL not in board.card(card.id).labels
    assert "indexing failed for TC-01" in board.comments[-1][1]

    index.upsert = working
    assert store.retry_index(drafts[0]["case_id"])
    drain(pipeline)

    assert TEST_CASES_REVIEWED_LABEL in board.card(card.id).labels


def test_rejecting_every_draft_leaves_the_review_label_off(tmp_path):
    board, card, pipeline, store, _, drafts = review_setup(
        tmp_path, case_for("AC-107-1", AC107_1),
    )

    decide(store, drafts[0], "reject")
    drain(pipeline)

    assert TEST_CASES_REVIEWED_LABEL not in board.card(card.id).labels
    assert "no acceptance criterion has an approved case" in board.comments[-1][1]
    with pytest.raises(ValueError):
        decide(store, drafts[0])


def test_a_database_from_before_rejection_is_upgraded_in_place(tmp_path):
    _, _, _, store, _, drafts = review_setup(tmp_path, case_for("AC-107-1", AC107_1))
    path = tmp_path / "workflow.sqlite3"
    with sqlite3.connect(path) as db:
        created = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='manual_test_cases'"
        ).fetchone()[0]
        old = created.replace(", 'rejected'", "").replace(",\n    rejected_by TEXT", "")
        assert old != created and "rejected" not in old
        # Keep the other tables' references on the name, not on the renamed table.
        db.execute("PRAGMA legacy_alter_table=ON")
        db.execute("ALTER TABLE manual_test_cases RENAME TO current_cases")
        db.execute(old.replace('"manual_test_cases"', "manual_test_cases"))
        names = ", ".join(row[1] for row in db.execute("PRAGMA table_info(manual_test_cases)"))
        db.execute(f"INSERT INTO manual_test_cases ({names}) SELECT {names} FROM current_cases")
        db.execute("DROP TABLE current_cases")

    upgraded = ManualTestCaseStore(Database(path))
    upgraded.reject(drafts[0]["case_id"], "qa", drafts[0]["revision"])

    assert [item["status"] for item in upgraded.list_cases()] == ["rejected"]
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
