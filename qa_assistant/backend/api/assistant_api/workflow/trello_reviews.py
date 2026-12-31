"""Durable Trello ticket review and comment delivery."""

import fcntl
import logging
import sqlite3
import threading
from functools import lru_cache
from pathlib import Path

import requests
from meilisearch.errors import MeilisearchError

from backend.adapters.github.tickets import GitHubTicketFormatError, parse_ticket
from backend.adapters.trello.client import TrelloClient
from backend.adapters.trello.models import FORMAT_ERROR_LABEL, BoardEvent, TrelloError, TrelloMissingLabelError
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.domain.models import ReviewStatus, Ticket
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.documents import utc_now
from backend.api.assistant_api.workflow.github_comment import render_format_comment, render_review_comment

logger = logging.getLogger("qa_assistant.trello_review")
OUTCOME_LABELS = {
    "Needs Answers": "Needs_Answers",
    "AI Approved": "AI_Approved",
    "Review Error": "Review_Error",
}
WORKFLOW_LABELS = (
    "Not Started", "Reviewing", "Needs Answers", "Answers Provided",
    "AI Approved", "Review Error", "Human Approved", "Test Cases Written",
    *OUTCOME_LABELS.values(),
)


class TrelloReviewQueue:
    def __init__(self, database: Database, database_path: Path):
        self._database = database
        self.lock_path = database_path.with_name(database_path.name + ".trello-review.lock")

    def enqueue(self, event: BoardEvent) -> str:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            row = db.execute(
                "SELECT card_id, state FROM trello_review_jobs WHERE action_id=?", (event.action_id,)
            ).fetchone()
            if row:
                if row["card_id"] != event.card_id:
                    raise ValueError("Trello action ID conflicts with an existing card")
                if row["state"] == "failed":
                    db.execute("UPDATE trello_review_jobs SET state='pending', error_type=NULL, updated_at=? "
                               "WHERE action_id=?", (now, event.action_id))
                    return "requeued"
                return row["state"]
            db.execute(
                "INSERT INTO trello_review_jobs (action_id, card_id, member, state, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?, ?)",
                (event.action_id, event.card_id, event.member, now, now),
            )
        return "queued"

    def recover(self) -> None:
        with self._database.transaction(write=True) as db:
            db.execute("UPDATE trello_review_jobs SET state='pending' WHERE state='reviewing'")
            db.execute("UPDATE trello_review_jobs SET state='ready_comment' WHERE state='preparing'")
            db.execute("UPDATE trello_review_jobs SET state='ready_update' WHERE state='updating'")
            count = db.execute(
                "UPDATE trello_review_jobs SET state='uncertain', updated_at=? WHERE state='posting'",
                (utc_now(),),
            ).rowcount
        if count:
            logger.warning("Trello comment delivery uncertain count=%s; inspect cards before retrying", count)

    def claim(self):
        with self._database.transaction(write=True) as db:
            row = db.execute(
                "SELECT * FROM trello_review_jobs WHERE state IN ('pending','ready_comment','ready_update') "
                "ORDER BY CASE state WHEN 'ready_update' THEN 0 WHEN 'ready_comment' THEN 1 ELSE 2 END, rowid "
                "LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            state = {"pending": "reviewing", "ready_comment": "preparing", "ready_update": "updating"}[row["state"]]
            db.execute("UPDATE trello_review_jobs SET state=?, updated_at=? WHERE action_id=?",
                       (state, utc_now(), row["action_id"]))
            return dict(row), state

    def update(self, action_id: str, state: str, **fields) -> None:
        allowed = {"ticket", "review_id", "comment", "outcome", "error_type"}
        if set(fields) - allowed:
            raise ValueError("Invalid Trello review job field")
        columns = ["state=?", "updated_at=?"] + [f"{name}=?" for name in fields]
        with self._database.transaction(write=True) as db:
            db.execute(f"UPDATE trello_review_jobs SET {', '.join(columns)} WHERE action_id=?",
                       (state, utc_now(), *fields.values(), action_id))

    def newer_exists(self, action_id: str, card_id: str) -> bool:
        with self._database.transaction() as db:
            return db.execute(
                "SELECT 1 FROM trello_review_jobs WHERE card_id=? AND rowid > "
                "(SELECT rowid FROM trello_review_jobs WHERE action_id=?) LIMIT 1",
                (card_id, action_id),
            ).fetchone() is not None

    def release_done_format_label(self, card_id: str) -> None:
        with self._database.transaction(write=True) as db:
            db.execute("DELETE FROM trello_done_label_ownership WHERE card_id=? AND label_name=?",
                       (card_id, FORMAT_ERROR_LABEL))

    def retry_update(self, action_id: str) -> str:
        with self._database.transaction(write=True) as db:
            changed = db.execute(
                "UPDATE trello_review_jobs SET state='ready_update', error_type=NULL, updated_at=? "
                "WHERE action_id=? AND state='failed_update'", (utc_now(), action_id),
            ).rowcount
        return "queued" if changed else "not_retryable"


@lru_cache
def get_trello_review_queue() -> TrelloReviewQueue:
    settings = Settings.from_env()
    return TrelloReviewQueue(Database(settings.database_path), settings.database_path)


def _label(board: TrelloClient, card_id: str, label: str) -> None:
    board.update_labels(card_id, add=(label,), remove=tuple(item for item in WORKFLOW_LABELS if item != label))


def _failure_comment(reason: str, action_id: str) -> str:
    return (
        f"## QA Assistant review\n\nThe review could not be completed: {reason}\n\n"
        "Fix the cause, then move the card from Draft to To Do again.\n\n"
        f"<!-- qa-assistant-review-error:{action_id} -->"
    )


def process_review(queue: TrelloReviewQueue, job: dict, board: TrelloClient, services_factory) -> None:
    action_id, card_id = job["action_id"], job["card_id"]
    if job["ticket"]:
        ticket = Ticket.model_validate_json(job["ticket"])
    else:
        card = board.card(card_id)
        try:
            ticket = parse_ticket(card.name, card.desc, trello=True)
        except GitHubTicketFormatError as exc:
            logger.warning("Trello ticket format invalid action_id=%s card_id=%s reason=%s",
                           action_id, card_id, str(exc).replace("GitHub issue", "Trello card"))
            comment = (render_format_comment(str(exc).replace("GitHub issue", "Trello card"), action_id)
                       .replace("Issue title", "Card title")
                       .replace("Draft to Backlog", "Draft to To Do"))
            queue.update(action_id, "ready_comment", comment=comment, outcome="format")
            return
        queue.update(action_id, "reviewing", ticket=ticket.model_dump_json())
    logger.info("Trello ticket prepared action_id=%s card_id=%s ticket_id=%s",
                action_id, card_id, ticket.id)
    services = services_factory()
    _label(board, card_id, "Reviewing")
    logger.info("Trello review started action_id=%s card_id=%s ticket_id=%s",
                action_id, card_id, ticket.id)
    try:
        review, _ = services.reviews.request_review(
            ticket.id, "trello-webhook", idempotency_key=action_id, ticket=ticket,
            source_platform="trello",
        )
        if review.status == ReviewStatus.BLOCKED:
            reason = review.report.summary if review.report else "The review was blocked."
            queue.update(action_id, "ready_comment", review_id=review.id, outcome="Review Error",
                         comment=_failure_comment(reason, action_id))
            logger.warning("Trello review blocked action_id=%s card_id=%s review_id=%s",
                           action_id, card_id, review.id)
            return
        if review.status not in {ReviewStatus.AWAITING_ASSESSMENT, ReviewStatus.AWAITING_CLARIFICATION}:
            raise ValueError("Trello review returned an unexpected status")
        if review.report is None or review.report.mode != "live" or review.report.ticket_assessment is None:
            raise ValueError("Trello review did not return a model assessment")
        comment = render_review_comment(review)
    except (ValueError, OSError, requests.RequestException, MeilisearchError) as exc:
        queue.update(action_id, "ready_comment", outcome="Review Error", error_type=type(exc).__name__,
                     comment=_failure_comment(f"{type(exc).__name__} while reviewing the card.", action_id))
        logger.error("Trello review failed action_id=%s error_type=%s", action_id, type(exc).__name__)
        return
    outcome = "Needs Answers" if review.status == ReviewStatus.AWAITING_CLARIFICATION else "AI Approved"
    state = "ready_update" if outcome == "AI Approved" else "ready_comment"
    queue.update(action_id, state, review_id=review.id, comment=comment, outcome=outcome)
    logger.info("Trello review completed action_id=%s card_id=%s review_id=%s status=%s",
                action_id, card_id, review.id, review.status)


def process_comment(queue: TrelloReviewQueue, job: dict, board: TrelloClient) -> None:
    if job["outcome"] == "format":
        card = board.card(job["card_id"])
        try:
            parse_ticket(card.name, card.desc, trello=True)
        except GitHubTicketFormatError:
            pass
        else:
            queue.update(job["action_id"], "done")
            logger.info("Trello format comment skipped because the card is already valid action_id=%s card_id=%s",
                        job["action_id"], job["card_id"])
            return
    queue.update(job["action_id"], "posting")
    try:
        board.add_comment(job["card_id"], job["comment"])
    except (TrelloError, ValueError, OSError, requests.RequestException) as exc:
        queue.update(job["action_id"], "uncertain", error_type=type(exc).__name__)
        logger.error("Trello comment delivery uncertain action_id=%s", job["action_id"])
        return
    queue.update(job["action_id"],
                 "ready_update" if job["outcome"] in {"Needs Answers", "format", "Review Error"} else "done")
    logger.info("Trello %s comment posted action_id=%s card_id=%s review_id=%s",
                "format" if job["outcome"] == "format" else "review",
                job["action_id"], job["card_id"], job["review_id"])


def process_update(queue: TrelloReviewQueue, job: dict, board: TrelloClient) -> None:
    if queue.newer_exists(job["action_id"], job["card_id"]):
        queue.update(job["action_id"],
                     "ready_comment" if job["outcome"] == "AI Approved" and job["comment"] else "done")
        logger.info("Trello review update skipped for newer action action_id=%s card_id=%s",
                    job["action_id"], job["card_id"])
        return
    if job["outcome"] == "format":
        card = board.card(job["card_id"])
        if card.list_name != "To Do":
            queue.update(job["action_id"], "done")
            logger.info("Trello format update skipped because card left To Do action_id=%s card_id=%s",
                        job["action_id"], job["card_id"])
            return
        try:
            parse_ticket(card.name, card.desc, trello=True)
        except GitHubTicketFormatError:
            pass
        else:
            queue.update(job["action_id"], "done")
            logger.info("Trello format update skipped because card is already valid action_id=%s card_id=%s",
                        job["action_id"], job["card_id"])
            return
    if job["outcome"] == "format":
        label = FORMAT_ERROR_LABEL
        queue.release_done_format_label(job["card_id"])
        board.update_labels(job["card_id"], add=(label,))
    else:
        label = OUTCOME_LABELS.get(job["outcome"], job["outcome"])
        _label(board, job["card_id"], label)
    if job["outcome"] != "AI Approved":
        board.move_card(job["card_id"], "Draft")
    queue.update(job["action_id"],
                 "ready_comment" if job["outcome"] == "AI Approved" and job["comment"] else "done")
    logger.info("Trello review update applied action_id=%s card_id=%s label=%r list=%s",
                job["action_id"], job["card_id"], label,
                "unchanged" if job["outcome"] == "AI Approved" else "Draft")


class TrelloReviewWorker:
    def __init__(self, queue: TrelloReviewQueue):
        self._queue = queue
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="trello-review-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            logger.warning("Trello review worker is still processing during shutdown")

    def _run(self) -> None:
        from backend.api.assistant_api.routes.workflow_dependencies import get_services

        with self._queue.lock_path.open("a") as lock:
            while not self._stop.is_set():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self._stop.wait(2)
            else:
                return
            logger.info("Trello review worker started")
            needs_recovery = True
            while not self._stop.is_set():
                try:
                    if needs_recovery:
                        self._queue.recover()
                        needs_recovery = False
                    claimed = self._queue.claim()
                    if claimed is None:
                        self._stop.wait(2)
                        continue
                    job, phase = claimed
                    try:
                        settings = Settings.from_env()
                        board = TrelloClient(settings.trello_api_key.get_secret_value(),
                                             settings.trello_token.get_secret_value(), settings.trello_board_id)
                        if phase == "reviewing":
                            process_review(self._queue, job, board, get_services)
                        elif phase == "preparing":
                            process_comment(self._queue, job, board)
                        else:
                            process_update(self._queue, job, board)
                    except (TrelloError, ValueError, OSError, requests.RequestException, MeilisearchError) as exc:
                        self._queue.update(job["action_id"],
                                           "failed_update" if phase == "updating" else "failed",
                                           error_type=type(exc).__name__)
                        if isinstance(exc, TrelloMissingLabelError) and (
                            exc.label in WORKFLOW_LABELS or exc.label == FORMAT_ERROR_LABEL
                        ):
                            logger.error("Trello review action failed action_id=%s phase=%s error_type=%s missing_label=%s",
                                         job["action_id"], phase, type(exc).__name__, exc.label)
                        else:
                            logger.error("Trello review action failed action_id=%s phase=%s error_type=%s",
                                         job["action_id"], phase, type(exc).__name__)
                except sqlite3.Error as exc:
                    logger.error("Trello review queue failed error_type=%s", type(exc).__name__)
                    needs_recovery = True
                    self._stop.wait(5)
