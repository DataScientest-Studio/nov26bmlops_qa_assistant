import sqlite3

import pytest

from backend.adapters.trello.models import BoardEvent
from backend.api.assistant_api.core.schemas import ManualTestCase
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.manual_test_cases import (
    CaseConflictError,
    ManualTestCaseStore,
)


def sample_case(title="Check saved fares"):
    return ManualTestCase(
        title=title,
        level="integration",
        criterion_id="AC-107-2",
        criterion="Repeated ingestion does not duplicate data.",
        preconditions=["A temporary database is configured."],
        steps=["Ingest the same source twice."],
        expected="Only one copy of each row is stored.",
        basis="Ticket acceptance criterion AC-107-2.",
    )


def create_draft(store, action_id="action-1", card_id="card-1", ticket_id="TX-107"):
    event = BoardEvent(action_id, "card_moved", card_id, "qa")
    store.enqueue(event)
    store.update_job(action_id, "processing")
    store.save_generation(action_id, ticket_id, [sample_case()], [])
    return next(
        item
        for item in store.list_cases("draft")
        if item["source_action_id"] == action_id
    )


def test_manual_case_text_is_normalized_and_blank_steps_are_rejected():
    normalized = ManualTestCase.model_validate({
        **sample_case().model_dump(),
        "title": "  Check saved fares  ",
        "steps": ["  Ingest twice.  "],
    })
    assert normalized.title == "Check saved fares"

    invalid = sample_case().model_dump()
    invalid["steps"] = [" "]
    with pytest.raises(ValueError, match="nonblank step"):
        ManualTestCase.model_validate(invalid)


def test_case_can_be_approved_without_duplicate_check_and_queues_indexing(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    draft = create_draft(store)
    assert draft["case_id"] == "TC-01"
    approved_case = store.approve(draft["case_id"], "qa", draft["revision"])

    assert approved_case["status"] == "approved"
    assert approved_case["index_state"] == "pending"
    index_job = store.claim_index_job()
    assert index_job["case_id"] == draft["case_id"]
    store.update_index_job(draft["case_id"], "indexed")
    assert store.get_case(draft["case_id"])["index_state"] == "indexed"


def test_editing_a_case_invalidates_an_old_duplicate_review(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    draft = create_draft(store)
    pool_version, _ = store.approved_snapshot()
    store.record_duplicate_review(draft["case_id"], "qa", draft["revision"], pool_version, [])
    edited = store.update_draft(
        draft["case_id"], sample_case("Updated title"), "qa", draft["revision"]
    )

    with pytest.raises(CaseConflictError, match="outdated"):
        store.approve(draft["case_id"], "qa", edited["revision"], pool_version)


def test_failed_index_job_can_be_retried_without_reversing_approval(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    draft = create_draft(store)
    pool_version, _ = store.approved_snapshot()
    store.record_duplicate_review(draft["case_id"], "qa", draft["revision"], pool_version, [])
    approved = store.approve(draft["case_id"], "qa", draft["revision"], pool_version)
    store.claim_index_job()
    store.update_index_job(draft["case_id"], "failed", "MeilisearchError")

    assert store.retry_index(draft["case_id"]) is True
    assert store.retry_index(draft["case_id"]) is False
    case_row = store.get_case(draft["case_id"])
    assert case_row["status"] == "approved"
    assert case_row["index_state"] == "pending"
    assert approved["status"] == "approved"


def test_duplicate_link_requires_a_current_match_from_duplicate_check(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    first = create_draft(store)
    approved = store.approve(first["case_id"], "qa", first["revision"])

    second = create_draft(store, action_id="action-2", card_id="card-2", ticket_id="TX-108")
    version, pool = store.approved_snapshot()
    assert pool[0]["case_id"] == approved["case_id"]
    store.record_duplicate_review(
        second["case_id"],
        "qa",
        second["revision"],
        version,
        [{"case_id": approved["case_id"], "reason": "Same behavior."}],
    )

    linked = store.link_duplicate(
        second["case_id"], approved["case_id"], "qa", second["revision"], version
    )
    assert linked["status"] == "linked"
    assert linked["duplicate_case"]["case_id"] == approved["case_id"]
    assert store.list_cases("linked")[0]["duplicate_case"]["case_id"] == approved["case_id"]
    with Database(tmp_path / "workflow.sqlite3").transaction() as db:
        row = db.execute(
            "SELECT ticket_id, card_id FROM manual_test_case_links WHERE case_id=?",
            (approved["case_id"],),
        ).fetchone()
    assert tuple(row) == ("TX-108", "card-2")
    approved_again = store.get_case(approved["case_id"])
    assert approved_again["linked_tickets"][0]["ticket_id"] == "TX-108"
    generation = next(
        item for item in store.list_generations() if item["action_id"] == "action-2"
    )
    assert generation["case_count"] == 0
    assert generation["linked_count"] == 1


def test_generation_history_includes_ticket_id_and_creation_time(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    create_draft(store)

    generation = store.list_generations()[0]

    assert generation["ticket_id"] == "TX-107"
    assert generation["created_at"]
    assert generation["case_count"] == 1


def test_already_covered_generation_is_distinct_in_history_and_comment(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    event = BoardEvent("covered-action", "card_moved", "card-107", "qa")
    store.enqueue(event)
    store.update_job(event.action_id, "processing")

    comment = store.save_generation(
        event.action_id,
        "TX-107",
        [],
        [],
        outcome="already_covered",
    )
    generation = store.list_generations()[0]

    assert "already cover all acceptance criteria" in comment
    assert generation["generation_outcome"] == "already_covered"
    assert generation["comment"] == comment
    assert generation["case_count"] == 0


def test_generation_exclusions_are_preserved_in_comment(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    event = BoardEvent("warning-action", "card_moved", "card-107", "qa")
    store.enqueue(event)
    store.update_job(event.action_id, "processing")
    warning = "Excluded a case with an unknown acceptance criterion."

    comment = store.save_generation(
        event.action_id,
        "TX-107",
        [sample_case()],
        [],
        outcome="generated_with_warnings",
        warnings=[warning],
    )

    assert warning in comment
    assert store.list_generations()[0]["generation_outcome"] == "generated_with_warnings"


@pytest.mark.parametrize("count", [12, 100])
def test_generation_warnings_are_stored_when_comment_is_limited(tmp_path, count):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    event = BoardEvent("warnings", "card_moved", "card-107", "qa")
    store.enqueue(event)
    store.update_job(event.action_id, "processing")
    warnings = [f"Warning {i}: " + "x" * 400 for i in range(count)]

    comment = store.save_generation(
        event.action_id, "TX-107", [sample_case()], [],
        outcome="generated_with_warnings", warnings=warnings,
    )

    assert len(comment) <= 15_000
    assert "Warning 11:" in comment
    assert "Streamlit Test Cases page" in comment
    if count == 100:
        assert "additional warning(s) omitted" in comment
        assert "Warning 99:" not in comment
    assert store.list_generations()[0]["warnings"] == warnings


def test_requeued_generation_does_not_show_old_warnings(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    event = BoardEvent("retry", "card_moved", "card-107", "qa")
    store.enqueue(event)
    store.update_job(event.action_id, "processing")
    store.save_generation(event.action_id, "TX-107", [], [], warnings=["Old warning"])
    store.update_job(event.action_id, "failed")

    assert store.enqueue(event) == "requeued"
    assert store.list_generations()[0]["warnings"] == []


def test_flush_removes_case_history_and_resets_case_ids(tmp_path):
    database = Database(tmp_path / "workflow.sqlite3")
    store = ManualTestCaseStore(database)
    draft = create_draft(store)
    approved = store.approve(draft["case_id"], "qa", draft["revision"])
    index_job = store.claim_index_job()
    store.update_index_job(index_job["case_id"], "indexed")
    linked_draft = create_draft(
        store,
        action_id="action-linked",
        card_id="card-linked",
        ticket_id="TX-108",
    )
    pool_version, _ = store.approved_snapshot()
    store.record_duplicate_review(
        linked_draft["case_id"],
        "qa",
        linked_draft["revision"],
        pool_version,
        [{"case_id": approved["case_id"], "reason": "Same behavior."}],
    )
    store.link_duplicate(
        linked_draft["case_id"],
        approved["case_id"],
        "qa",
        linked_draft["revision"],
        pool_version,
    )
    reviewed_draft = create_draft(store, action_id="action-reviewed", card_id="card-reviewed")
    store.record_duplicate_review(
        reviewed_draft["case_id"],
        "qa",
        reviewed_draft["revision"],
        pool_version,
        [],
    )

    removed = store.flush()

    assert removed["cases"] == 3
    assert removed["generation_jobs"] == 3
    assert removed["revisions"] == 3
    assert removed["links"] == 1
    assert removed["duplicate_reviews"] == 1
    assert removed["index_jobs"] == 1
    assert store.list_cases("draft") == []
    assert store.list_cases("approved") == []
    assert store.list_generations() == []
    assert store.claim_index_job() is None
    with database.transaction() as db:
        assert db.execute(
            "SELECT COUNT(*) FROM manual_test_case_revisions"
        ).fetchone()[0] == 0

    next_draft = create_draft(store, action_id="action-next")
    assert approved["case_id"] == "TC-01"
    assert next_draft["case_id"] == "TC-01"
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with database.transaction(write=True) as db:
            db.execute("DELETE FROM manual_test_case_revisions")


def test_case_ids_increment_sequentially(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))

    first = create_draft(store, action_id="action-1", ticket_id="TX-107")
    second = create_draft(store, action_id="action-2", ticket_id="TX-108")

    assert first["case_id"] == "TC-01"
    assert second["case_id"] == "TC-02"


def test_cases_from_the_same_ticket_cannot_be_linked(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    first = create_draft(store, action_id="action-1", ticket_id="TX-107")
    approved = store.approve(first["case_id"], "qa", first["revision"])
    second = create_draft(store, action_id="action-2", ticket_id="TX-107")
    version, _ = store.approved_snapshot()
    store.record_duplicate_review(
        second["case_id"],
        "qa",
        second["revision"],
        version,
        [{"case_id": approved["case_id"], "reason": "Same ticket."}],
    )

    with pytest.raises(ValueError, match="same ticket"):
        store.link_duplicate(
            second["case_id"], approved["case_id"], "qa", second["revision"], version
        )

    assert store.get_case(second["case_id"])["status"] == "draft"


def test_database_adds_ticket_id_to_existing_generation_jobs(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE trello_test_case_jobs ("
            "action_id TEXT PRIMARY KEY, card_id TEXT NOT NULL, member TEXT NOT NULL, "
            "state TEXT NOT NULL, comment TEXT, questions_json TEXT NOT NULL DEFAULT '[]', "
            "error_type TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO trello_test_case_jobs "
            "(action_id, card_id, member, state, created_at, updated_at) "
            "VALUES ('legacy-action', 'card-1', 'qa', 'completed', 'created', 'updated')"
        )

    Database(path)

    with sqlite3.connect(path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(trello_test_case_jobs)")}
        row = connection.execute(
            "SELECT ticket_id, generation_outcome, warnings_json FROM trello_test_case_jobs "
            "WHERE action_id='legacy-action'"
        ).fetchone()
    assert {"ticket_id", "generation_outcome", "warnings_json"} <= columns
    assert row == (None, "generated", "[]")
    assert ManualTestCaseStore(Database(path)).list_generations()[0]["warnings"] == []


def test_stale_approved_pool_invalidates_the_approval_snapshot(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    first = create_draft(store)
    pool_version, _ = store.approved_snapshot()
    store.record_duplicate_review(first["case_id"], "qa", first["revision"], pool_version, [])
    store.approve(first["case_id"], "qa", first["revision"], pool_version)

    second = create_draft(store, action_id="action-2", card_id="card-2")
    current_pool_version, _ = store.approved_snapshot()
    store.record_duplicate_review(
        second["case_id"], "qa", second["revision"], current_pool_version, []
    )
    with pytest.raises(CaseConflictError, match="pool changed"):
        store.approve(second["case_id"], "qa", second["revision"], pool_version)
