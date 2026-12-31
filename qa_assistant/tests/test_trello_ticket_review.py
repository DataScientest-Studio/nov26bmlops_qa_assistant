from types import SimpleNamespace
from unittest.mock import Mock
import logging
import time

import pytest

from backend.adapters.github.tickets import GitHubTicketFormatError, parse_ticket
from backend.adapters.trello.client import MemoryBoard, TrelloClient
from backend.adapters.trello.models import BoardEvent, Card, TrelloError, TrelloMissingLabelError
from backend.api.assistant_api.domain.models import Report, Review, ReviewStatus, TicketAssessment
from backend.api.assistant_api.rag.index import MemoryIndex
from backend.api.assistant_api.rag.chunking import chunk_stories
from backend.api.assistant_api.rag.models import ChunkKind
from backend.api.assistant_api.rag.retriever import IndexRetriever
from backend.api.assistant_api.rag.trello_done import _digest, sync_done_cards
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.workflow.service import ReviewService
from backend.api.assistant_api.workflow.trello_reviews import (
    TrelloReviewQueue, TrelloReviewWorker, WORKFLOW_LABELS, process_comment, process_review, process_update,
)
from trello_fixtures import FakeResponse, FakeSession

BODY = (
    "### Story\nAs a client I want validation.\n"
    "### Acceptance criteria\n- AC-101-1: Invalid inputs return 422.\n"
    "### Reference\n- [§5.1](https://example.test/spec)\n"
)


@pytest.fixture
def setup(tmp_path):
    database = Database(tmp_path / "workflow.sqlite3")
    queue = TrelloReviewQueue(database, tmp_path / "workflow.sqlite3")
    board = MemoryBoard((*WORKFLOW_LABELS, "RAG_Format_Error", "Format_Error"))
    board.add_card(Card("c1", "TX-101: Validation", BODY, "To Do", (), (), "abc",
                        "https://trello.com/c/abc"))
    event = BoardEvent("action-1", "card_moved", "c1", "alice", "Draft", "To Do")
    return database, queue, board, event


def job(queue):
    claimed = queue.claim()
    assert claimed is not None
    return claimed


@pytest.mark.parametrize("line", [
    "- AC-101-1: Invalid inputs return 422.",
    "- [ ] AC-101-1: Invalid inputs return 422.",
])
def test_trello_accepts_checkbox_and_plain_criteria(line):
    ticket = parse_ticket("TX-101: Validation", BODY.replace(
        "- AC-101-1: Invalid inputs return 422.", line), trello=True)
    assert ticket.acceptance_criteria[0].id == "AC-101-1"
    with pytest.raises(GitHubTicketFormatError):
        parse_ticket("TX-101: Validation", BODY)


@pytest.mark.parametrize("status,label,list_name", [
    (ReviewStatus.AWAITING_ASSESSMENT, "AI_Approved", "To Do"),
    (ReviewStatus.AWAITING_CLARIFICATION, "Needs_Answers", "Draft"),
    (ReviewStatus.BLOCKED, "Review_Error", "Draft"),
])
def test_review_uses_card_without_pr_and_applies_outcome(setup, status, label, list_name):
    _, queue, board, event = setup
    review = Review(id="r1", ticket_id="TX-101", issue_number=None, status=status,
                    requested_by="trello-webhook", created_at="now", updated_at="now",
                    report=Report(mode="live", ticket_id="TX-101", summary="Summary",
                                  ticket_assessment=TicketAssessment(summary="Assessment")))
    reviews = Mock()
    reviews.request_review.return_value = (review, True)
    queue.enqueue(event)
    first, phase = job(queue)
    assert phase == "reviewing"
    process_review(queue, first, board, lambda: SimpleNamespace(reviews=reviews))
    assert reviews.request_review.call_args.kwargs["source_platform"] == "trello"
    assert reviews.request_review.call_args.kwargs["ticket"].story
    assert board.card("c1").desc == BODY
    if status == ReviewStatus.AWAITING_ASSESSMENT:
        update, phase = job(queue)
        assert phase == "updating"
        process_update(queue, update, board)
    comment, phase = job(queue)
    assert phase == "preparing"
    assert board.card("c1").list_name == "To Do"
    process_comment(queue, comment, board)
    assert "QA Assistant review" in board.comments[-1][1]
    if status != ReviewStatus.AWAITING_ASSESSMENT:
        update, phase = job(queue)
        assert phase == "updating"
        process_update(queue, update, board)
    assert label in board.card("c1").labels
    assert board.card("c1").list_name == list_name
    assert queue.enqueue(event) == "done"


def test_trello_posts_the_recorded_concise_review_version(setup):
    _, queue, board, event = setup
    review = Review(
        id="r1", ticket_id="TX-101", issue_number=None,
        status=ReviewStatus.AWAITING_ASSESSMENT, requested_by="trello-webhook",
        created_at="now", updated_at="now",
        report=Report(
            mode="live", ticket_id="TX-101", summary="Detailed summary",
            ticket_review_prompt_version="v2",
            ticket_assessment=TicketAssessment(summary="Short summary"),
        ),
    )
    reviews = Mock()
    reviews.request_review.return_value = (review, True)
    queue.enqueue(event)
    process_review(queue, job(queue)[0], board, lambda: SimpleNamespace(reviews=reviews))
    process_update(queue, job(queue)[0], board)
    process_comment(queue, job(queue)[0], board)

    assert "**Prompt:** v2" in board.comments[-1][1]
    assert "Short summary" in board.comments[-1][1]
    assert "Detailed summary" not in board.comments[-1][1]
    assert "AI_Approved" in board.card("c1").labels


@pytest.mark.parametrize("existing_labels", [(), ("AI_Approved",)])
def test_invalid_card_comments_without_initializing_review(setup, existing_labels):
    _, queue, board, event = setup
    board.set_description("c1", "invalid")
    board.update_labels("c1", add=existing_labels)
    queue.enqueue(event)
    item, _ = job(queue)
    services = Mock()
    process_review(queue, item, board, services)
    services.assert_not_called()
    item, phase = job(queue)
    assert phase == "preparing"
    process_comment(queue, item, board)
    assert "ticket format required" in board.comments[0][1]
    assert board.card("c1").desc == "invalid"
    item, phase = job(queue)
    assert phase == "updating"
    process_update(queue, item, board)
    assert set(board.card("c1").labels) == {*existing_labels, "Format_Error"}
    assert board.card("c1").list_name == "Draft"
    assert queue.enqueue(event) == "done"


def test_format_update_retry_does_not_repeat_the_comment(setup):
    _, queue, board, event = setup
    board.set_description("c1", "invalid")
    queue.enqueue(event)
    item, _ = job(queue)
    process_review(queue, item, board, Mock())
    item, _ = job(queue)
    process_comment(queue, item, board)
    item, _ = job(queue)
    original_move = board.move_card
    board.move_card = Mock(side_effect=TrelloError("move failed"))
    with pytest.raises(TrelloError):
        process_update(queue, item, board)
    queue.update(event.action_id, "failed_update")
    board.move_card = original_move

    assert queue.retry_update(event.action_id) == "queued"
    item, _ = job(queue)
    process_update(queue, item, board)
    assert board.card("c1").labels == ("Format_Error",)
    assert board.card("c1").list_name == "Draft"
    assert len(board.comments) == 1


def test_format_error_label_stays_until_manually_removed(setup):
    _, queue, board, event = setup
    board.set_description("c1", "invalid")
    queue.enqueue(event)
    item, _ = job(queue)
    process_review(queue, item, board, Mock())
    item, _ = job(queue)
    process_comment(queue, item, board)
    item, _ = job(queue)
    process_update(queue, item, board)

    board.set_description("c1", BODY)
    board.move_card("c1", "To Do")
    queue.enqueue(BoardEvent("action-2", "card_moved", "c1", "alice", "Draft", "To Do"))
    review = Review(id="r1", ticket_id="TX-101", issue_number=None,
                    status=ReviewStatus.AWAITING_ASSESSMENT, requested_by="trello-webhook",
                    created_at="now", updated_at="now",
                    report=Report(mode="live", ticket_id="TX-101", summary="Summary",
                                  ticket_assessment=TicketAssessment(summary="Assessment")))
    reviews = Mock()
    reviews.request_review.return_value = (review, True)
    item, _ = job(queue)
    process_review(queue, item, board, lambda: SimpleNamespace(reviews=reviews))
    assert set(board.card("c1").labels) == {"Format_Error", "Reviewing"}
    item, _ = job(queue)
    process_update(queue, item, board)
    assert set(board.card("c1").labels) == {"Format_Error", "AI_Approved"}
    item, _ = job(queue)
    process_comment(queue, item, board)

    board.update_labels("c1", remove=("Format_Error",))
    board.move_card("c1", "Draft")
    board.move_card("c1", "To Do")
    queue.enqueue(BoardEvent("action-3", "card_moved", "c1", "alice", "Draft", "To Do"))
    item, _ = job(queue)
    process_review(queue, item, board, lambda: SimpleNamespace(reviews=reviews))
    assert "Format_Error" not in board.card("c1").labels


def test_other_review_error_is_still_removed_when_review_starts(setup):
    _, queue, board, event = setup
    board.update_labels("c1", add=("Review_Error",))
    reviews = Mock()
    reviews.request_review.side_effect = ValueError("review failed")
    queue.enqueue(event)
    item, _ = job(queue)
    process_review(queue, item, board, lambda: SimpleNamespace(reviews=reviews))
    assert board.card("c1").labels == ("Reviewing",)


@pytest.mark.parametrize("change", ["fix_format", "leave_todo"])
def test_format_update_does_not_override_a_newer_card_change(setup, change):
    _, queue, board, event = setup
    board.set_description("c1", "invalid")
    queue.enqueue(event)
    item, _ = job(queue)
    process_review(queue, item, board, Mock())
    item, _ = job(queue)
    process_comment(queue, item, board)
    if change == "fix_format":
        board.set_description("c1", BODY)
    else:
        board.move_card("c1", "Done")
    item, _ = job(queue)
    process_update(queue, item, board)
    assert board.card("c1").labels == ()
    assert board.card("c1").list_name == ("To Do" if change == "fix_format" else "Done")
    assert queue.enqueue(event) == "done"


def test_interrupted_comment_is_uncertain_not_reposted(setup):
    database, queue, board, event = setup
    queue.enqueue(event)
    item, _ = job(queue)
    queue.update(item["action_id"], "ready_comment", comment="text", outcome="format")
    item, phase = job(queue)
    assert phase == "preparing"
    queue.update(item["action_id"], "posting")
    queue.recover()
    assert queue.claim() is None
    with database.transaction() as db:
        assert db.execute("SELECT state FROM trello_review_jobs").fetchone()["state"] == "uncertain"


def test_ambiguous_comment_response_does_not_retry(setup):
    database, queue, board, event = setup
    queue.enqueue(event)
    item, _ = job(queue)
    queue.update(item["action_id"], "ready_comment", comment="text", outcome="Needs Answers")
    item, _ = job(queue)
    board.add_comment = Mock(side_effect=ValueError("invalid response"))
    process_comment(queue, item, board)
    assert queue.enqueue(event) == "uncertain"
    assert queue.claim() is None
    with database.transaction() as db:
        assert db.execute("SELECT state FROM trello_review_jobs").fetchone()["state"] == "uncertain"


def test_review_failure_returns_card_to_draft(setup):
    _, queue, board, event = setup
    reviews = Mock()
    reviews.request_review.side_effect = ValueError("review failed")
    queue.enqueue(event)
    item, _ = job(queue)
    process_review(queue, item, board, lambda: SimpleNamespace(reviews=reviews))
    item, phase = job(queue)
    assert phase == "preparing"
    process_comment(queue, item, board)
    assert "could not be completed" in board.comments[-1][1]
    item, phase = job(queue)
    assert phase == "updating"
    process_update(queue, item, board)
    assert "Review_Error" in board.card("c1").labels
    assert board.card("c1").list_name == "Draft"


def test_retry_existing_failed_update_uses_trello_label_without_reposting_comment(setup):
    _, queue, board, event = setup
    queue.enqueue(event)
    item, _ = job(queue)
    queue.update(item["action_id"], "failed_update", outcome="Needs Answers", comment="already posted")

    assert queue.retry_update(event.action_id) == "queued"
    item, phase = job(queue)
    assert phase == "updating"
    process_update(queue, item, board)

    assert board.card("c1").labels == ("Needs_Answers",)
    assert board.card("c1").list_name == "Draft"
    assert board.comments == []
    assert queue.enqueue(event) == "done"


@pytest.mark.parametrize("outcome,label_id,move", [
    ("Needs Answers", "needs", True),
    ("AI Approved", "approved", False),
    ("Review Error", "error", True),
])
def test_update_uses_actual_board_labels(setup, outcome, label_id, move):
    _, queue, _, event = setup
    base = "https://t.test/1"
    session = FakeSession(base, {
        ("GET", "/cards/c1"): FakeResponse(data={
            "id": "c1", "name": "TX-101", "idList": "todo", "labels": [{"name": "Reviewing"}],
        }),
        ("GET", "/boards/b1/lists"): FakeResponse(data=[
            {"id": "todo", "name": "To Do"}, {"id": "draft", "name": "Draft"},
        ]),
        ("GET", "/boards/b1/labels"): FakeResponse(data=[
            {"id": "reviewing", "name": "Reviewing"},
            {"id": "needs", "name": "Needs_Answers"},
            {"id": "approved", "name": "AI_Approved"},
            {"id": "error", "name": "Review_Error"},
        ]),
        ("DELETE", "/cards/c1/idLabels/reviewing"): FakeResponse(data={}),
        ("POST", "/cards/c1/idLabels"): FakeResponse(data={}),
        ("PUT", "/cards/c1"): FakeResponse(data={}),
    })
    board = TrelloClient("key", "token", "b1", session=session, base_url=base)
    queue.enqueue(event)
    item, _ = job(queue)
    queue.update(item["action_id"], "ready_update", outcome=outcome)
    item, _ = job(queue)

    process_update(queue, item, board)

    writes = [(method, path, kwargs.get("json")) for method, path, kwargs in session.calls if method != "GET"]
    expected = [("DELETE", "/cards/c1/idLabels/reviewing", None),
                ("POST", "/cards/c1/idLabels", {"value": label_id})]
    if move:
        expected.append(("PUT", "/cards/c1", {"idList": "draft"}))
    assert writes == expected


def test_worker_processes_queued_review(setup, monkeypatch):
    database, queue, board, event = setup
    review = Review(id="r1", ticket_id="TX-101", issue_number=None,
                    status=ReviewStatus.AWAITING_CLARIFICATION, requested_by="trello-webhook",
                    created_at="now", updated_at="now",
                    report=Report(mode="live", ticket_id="TX-101", summary="Summary",
                                  ticket_assessment=TicketAssessment(summary="Assessment")))
    reviews = Mock()
    reviews.request_review.return_value = (review, True)
    secret = SimpleNamespace(get_secret_value=lambda: "test")
    settings = SimpleNamespace(trello_api_key=secret, trello_token=secret, trello_board_id="board")
    monkeypatch.setattr("backend.api.assistant_api.workflow.trello_reviews.Settings.from_env", lambda: settings)
    monkeypatch.setattr("backend.api.assistant_api.workflow.trello_reviews.TrelloClient", lambda *args: board)
    monkeypatch.setattr("backend.api.assistant_api.routes.workflow_dependencies.get_services",
                        lambda: SimpleNamespace(reviews=reviews))
    queue.enqueue(event)
    worker = TrelloReviewWorker(queue)
    worker.start()
    try:
        deadline = time.monotonic() + 8
        state = None
        while time.monotonic() < deadline:
            with database.transaction() as db:
                state = db.execute("SELECT state FROM trello_review_jobs").fetchone()["state"]
            if state == "done":
                break
            time.sleep(0.05)
        assert state == "done"
        assert board.card("c1").list_name == "Draft"
        assert len(board.comments) == 1
    finally:
        worker.stop()


@pytest.mark.parametrize("outcome,label", [
    ("Needs Answers", "Needs_Answers"),
    ("format", "Format_Error"),
])
def test_worker_logs_missing_workflow_label(setup, monkeypatch, caplog, outcome, label):
    database, queue, board, event = setup
    if outcome == "format":
        board.set_description("c1", "invalid")
    board.update_labels = Mock(side_effect=TrelloMissingLabelError(label))
    secret = SimpleNamespace(get_secret_value=lambda: "test")
    settings = SimpleNamespace(trello_api_key=secret, trello_token=secret, trello_board_id="board")
    monkeypatch.setattr("backend.api.assistant_api.workflow.trello_reviews.Settings.from_env", lambda: settings)
    monkeypatch.setattr("backend.api.assistant_api.workflow.trello_reviews.TrelloClient", lambda *args: board)
    queue.enqueue(event)
    item, _ = job(queue)
    queue.update(item["action_id"], "ready_update", outcome=outcome)
    worker = TrelloReviewWorker(queue)
    with caplog.at_level(logging.ERROR, logger="qa_assistant.trello_review"):
        worker.start()
        try:
            deadline = time.monotonic() + 8
            state = None
            while time.monotonic() < deadline:
                with database.transaction() as db:
                    state = db.execute("SELECT state FROM trello_review_jobs").fetchone()["state"]
                if state == "failed_update":
                    break
                time.sleep(0.05)
            assert state == "failed_update"
        finally:
            worker.stop()
    assert f"missing_label={label}" in caplog.text
    assert BODY not in caplog.text


def test_review_progress_is_logged_without_card_contents(setup, caplog):
    _, queue, board, event = setup
    board.set_description("c1", BODY.replace("As a client", "As a secret-customer"))
    review = Review(id="r1", ticket_id="TX-101", issue_number=None,
                    status=ReviewStatus.AWAITING_CLARIFICATION, requested_by="trello-webhook",
                    created_at="now", updated_at="now",
                    report=Report(mode="live", ticket_id="TX-101", summary="Summary",
                                  ticket_assessment=TicketAssessment(summary="Assessment")))
    reviews = Mock()
    reviews.request_review.return_value = (review, True)
    with caplog.at_level(logging.INFO, logger="qa_assistant.trello_review"):
        queue.enqueue(event)
        item, _ = job(queue)
        process_review(queue, item, board, lambda: SimpleNamespace(reviews=reviews))
        item, _ = job(queue)
        process_comment(queue, item, board)
        item, _ = job(queue)
        process_update(queue, item, board)
    assert "Trello review started action_id=action-1 card_id=c1 ticket_id=TX-101" in caplog.text
    assert "Trello review completed action_id=action-1 card_id=c1 review_id=r1" in caplog.text
    assert "Trello review comment posted action_id=action-1 card_id=c1 review_id=r1" in caplog.text
    assert "Trello review update applied action_id=action-1 card_id=c1" in caplog.text
    assert "secret-customer" not in caplog.text


def test_trello_done_sync_does_not_delete_github_history(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    index = MemoryIndex()
    ticket = parse_ticket("TX-102: Validation", BODY, trello=True)
    github_chunks = chunk_stories([ticket], source="github_issue/issue", content_hash="b" * 64)
    index.upsert(github_chunks)
    assert sync_done_cards(index, database, board, comments_enabled=True) == (1, 0)
    hits = index.search("validation", k=10, kinds=(ChunkKind.STORY,),
                        filters={"ticket_platform": "trello"})
    assert len(hits) == 1 and hits[0].chunk.issue_url == "https://trello.com/c/abc"
    assert len(index.search("validation", k=10, kinds=(ChunkKind.STORY,),
                            filters={"ticket_platform": "github"})) == 1
    board.set_description("c1", "invalid")
    assert sync_done_cards(index, database, board, comments_enabled=True) == (0, 1)
    assert sync_done_cards(index, database, board, comments_enabled=True) == (0, 1)
    assert len(board.comments) == 1
    assert not index.search("validation", k=10, kinds=(ChunkKind.STORY,),
                            filters={"ticket_platform": "trello"})
    assert all(not index.get(chunk.id).deleted for chunk in github_chunks)


def test_done_format_label_is_added_after_prior_warning_and_removed_when_fixed(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    board.set_description("c1", "invalid")
    index = MemoryIndex()
    board.add_comment("c1", "format warning already posted")
    board.update_labels("c1", add=("Review_Error",))
    with database.transaction(write=True) as db:
        db.execute("INSERT INTO trello_done_format_warnings VALUES (?, ?, 'posted', ?)",
                   ("c1", _digest(board.card("c1")), "now"))
    sync_done_cards(index, database, board, comments_enabled=True)
    assert board.card("c1").labels == ("Review_Error", "Format_Error")
    assert board.card("c1").list_name == "Done"
    assert len(board.comments) == 1
    sync_done_cards(index, database, board, comments_enabled=True)
    assert len(board.label_history) == 2
    assert len(board.comments) == 1

    board.set_description("c1", BODY)
    sync_done_cards(index, database, board, comments_enabled=True)
    assert board.card("c1").labels == ("Review_Error",)
    assert board.card("c1").list_name == "Done"
    assert len(board.comments) == 1
    assert index.search("validation", k=10, kinds=(ChunkKind.STORY,),
                        filters={"ticket_platform": "trello"})


def test_done_format_does_not_remove_preexisting_error_label(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    board.set_description("c1", "invalid")
    board.update_labels("c1", add=("Format_Error", "Review_Error", "AI_Approved"))
    index = MemoryIndex()

    sync_done_cards(index, database, board, comments_enabled=False)
    board.set_description("c1", BODY)
    sync_done_cards(index, database, board, comments_enabled=False)

    assert board.card("c1").labels == ("Format_Error", "Review_Error", "AI_Approved")
    assert board.card("c1").list_name == "Done"
    assert board.comments == []


def test_legacy_done_tracking_does_not_claim_shared_label(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    board.update_labels("c1", add=("RAG_Format_Error", "Format_Error"))
    with database.transaction(write=True) as db:
        db.execute("INSERT INTO trello_done_format_labels VALUES (?, 'owned', ?)", ("c1", "now"))

    sync_done_cards(MemoryIndex(), database, board, comments_enabled=False)

    assert board.card("c1").labels == ("RAG_Format_Error", "Format_Error")
    with database.transaction() as db:
        assert db.execute("SELECT state FROM trello_done_format_labels").fetchone()["state"] == "owned"
        assert db.execute("SELECT * FROM trello_done_label_ownership").fetchone() is None


def test_review_takes_over_done_label_and_keeps_it_for_manual_removal(setup):
    database, queue, board, event = setup
    board.move_card("c1", "Done")
    board.set_description("c1", "invalid")
    index = MemoryIndex()
    sync_done_cards(index, database, board, comments_enabled=False)
    with database.transaction() as db:
        assert db.execute("SELECT state FROM trello_done_label_ownership").fetchone()["state"] == "owned"

    board.move_card("c1", "Draft")
    board.move_card("c1", "To Do")
    queue.enqueue(event)
    item, _ = job(queue)
    process_review(queue, item, board, Mock())
    item, _ = job(queue)
    process_comment(queue, item, board)
    item, _ = job(queue)
    process_update(queue, item, board)
    with database.transaction() as db:
        assert db.execute("SELECT * FROM trello_done_label_ownership").fetchone() is None

    board.set_description("c1", BODY)
    board.move_card("c1", "Done")
    sync_done_cards(index, database, board, comments_enabled=False)
    assert board.card("c1").labels == ("Format_Error",)


def test_done_format_label_is_applied_with_comments_disabled(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    board.set_description("c1", "invalid")
    index = MemoryIndex()

    sync_done_cards(index, database, board, comments_enabled=False)
    assert board.card("c1").labels == ("Format_Error",)
    board.set_description("c1", BODY)
    sync_done_cards(index, database, board, comments_enabled=False)
    assert board.card("c1").labels == ()
    assert board.comments == []


def test_uncertain_done_label_addition_is_not_removed(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    board.set_description("c1", "invalid")
    original_add = board.add_label_if_absent

    def add_then_fail(card_id, label):
        original_add(card_id, label)
        raise TrelloError("response lost")

    board.add_label_if_absent = add_then_fail
    index = MemoryIndex()
    with pytest.raises(TrelloError):
        sync_done_cards(index, database, board, comments_enabled=True)
    assert len(board.comments) == 1
    board.set_description("c1", BODY)
    sync_done_cards(index, database, board, comments_enabled=True)
    assert board.card("c1").labels == ("Format_Error",)
    with database.transaction() as db:
        assert db.execute("SELECT state FROM trello_done_label_ownership").fetchone()["state"] == "uncertain"


def test_uncertain_done_label_removal_does_not_remove_a_readded_label(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    board.set_description("c1", "invalid")
    index = MemoryIndex()
    sync_done_cards(index, database, board, comments_enabled=False)
    board.set_description("c1", BODY)
    original_update = board.update_labels

    def remove_then_fail(card_id, *, add=(), remove=()):
        original_update(card_id, add=add, remove=remove)
        raise TrelloError("response lost")

    board.update_labels = remove_then_fail
    with pytest.raises(TrelloError):
        sync_done_cards(index, database, board, comments_enabled=False)
    original_update("c1", add=("Format_Error",))
    board.update_labels = original_update
    sync_done_cards(index, database, board, comments_enabled=False)
    assert board.card("c1").labels == ("Format_Error",)


def test_done_format_does_not_claim_label_added_during_check(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    board.set_description("c1", "invalid")

    def already_added(card_id, label):
        board.update_labels(card_id, add=(label,))
        return False

    board.add_label_if_absent = already_added
    index = MemoryIndex()
    sync_done_cards(index, database, board, comments_enabled=False)
    board.set_description("c1", BODY)
    sync_done_cards(index, database, board, comments_enabled=False)
    assert board.card("c1").labels == ("Format_Error",)


def test_done_label_ownership_is_uncertain_if_card_moves_during_addition(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    board.set_description("c1", "invalid")
    original_add = board.add_label_if_absent

    def add_then_move(card_id, label):
        added = original_add(card_id, label)
        board.move_card(card_id, "To Do")
        return added

    board.add_label_if_absent = add_then_move
    index = MemoryIndex()
    sync_done_cards(index, database, board, comments_enabled=False)
    with database.transaction() as db:
        assert db.execute("SELECT state FROM trello_done_label_ownership").fetchone()["state"] == "uncertain"
    board.move_card("c1", "Done")
    board.set_description("c1", BODY)
    sync_done_cards(index, database, board, comments_enabled=False)
    assert board.card("c1").labels == ("Format_Error",)


def test_stale_done_snapshot_does_not_change_label(setup):
    database, _, board, _ = setup
    board.move_card("c1", "Done")
    board.set_description("c1", "invalid")
    card = board.card("c1")
    board.card = Mock(return_value=Card(**{**card.__dict__, "desc": BODY}))

    assert sync_done_cards(MemoryIndex(), database, board, comments_enabled=False) == (0, 1)
    assert board.label_history == []
    with database.transaction() as db:
        assert db.execute("SELECT requested FROM trello_done_sync WHERE id=1").fetchone()["requested"] == 1


def test_review_history_is_filtered_by_platform_before_ranking():
    index = MemoryIndex()
    ticket = parse_ticket("TX-101: Validation", BODY, trello=True)
    for platform, source in (("github", "github_issue/issue"), ("trello", "trello_card/card")):
        other = ticket.model_copy(update={"id": f"TX-{102 if platform == 'github' else 103}"})
        chunks = [chunk.model_copy(update={"issue_url": f"https://example.test/{platform}"})
                  for chunk in chunk_stories([other], source=source, content_hash="a" * 64)]
        index.upsert(chunks)
    service = ReviewService(tickets=Mock(), reviews=Mock(), documents=Mock(), reader=Mock(),
                            sut_path=Mock(), retriever=IndexRetriever(index))
    github = service._related_done_tickets(ticket, [], "github")
    trello = service._related_done_tickets(ticket, [], "trello")
    assert [item.ticket_id for item in github] == ["TX-102"]
    assert [item.ticket_id for item in trello] == ["TX-103"]


def test_review_flags_require_integration_and_comments():
    from pydantic import ValidationError
    from backend.api.assistant_api.core.config import Settings

    with pytest.raises(ValidationError, match="GITHUB_REVIEW_COMMENT_ENABLED"):
        Settings(github_enabled=True, github_review_enabled=True)
    with pytest.raises(ValidationError, match="TRELLO_ENABLED"):
        Settings(trello_review_enabled=True, trello_review_comment_enabled=True)
