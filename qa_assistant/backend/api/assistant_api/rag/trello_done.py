"""Synchronize the configured Trello board's Done cards into the RAG index."""

import fcntl
import json
import logging
import sqlite3
import threading
import time

import requests
from meilisearch.errors import MeilisearchError

from backend.adapters.github.tickets import GitHubTicketFormatError, parse_ticket
from backend.adapters.trello.client import TrelloClient
from backend.adapters.trello.models import FORMAT_ERROR_LABEL, Card, TrelloError
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.rag.chunking import chunk_stories
from backend.api.assistant_api.rag.index import IndexingError, SearchIndex
from backend.api.assistant_api.rag.models import ChunkKind
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.documents import HeldOutDocument, content_hash, refuse_held_out, utc_now
from backend.api.assistant_api.workflow.github_comment import render_done_format_comment

logger = logging.getLogger("qa_assistant.trello_ingest")
TRELLO_SOURCE = "trello_card/"


def request_done_sync(database: Database) -> None:
    with database.transaction(write=True) as db:
        db.execute(
            "INSERT INTO trello_done_sync (id, requested, completed) VALUES (1, 1, 0) "
            "ON CONFLICT(id) DO UPDATE SET requested = requested + 1"
        )


def _digest(card: Card) -> str:
    return content_hash(json.dumps([card.name, card.desc], ensure_ascii=True))


def _format_label(database: Database, board: TrelloClient, card: Card, digest: str, *, invalid: bool) -> None:
    current = board.card(card.id)
    if current.list_name != "Done" or _digest(current) != digest:
        request_done_sync(database)
        return
    with database.transaction() as db:
        row = db.execute(
            "SELECT state FROM trello_done_label_ownership WHERE card_id=? AND label_name=?",
            (card.id, FORMAT_ERROR_LABEL),
        ).fetchone()
    state = row["state"] if row else None
    present = FORMAT_ERROR_LABEL in current.labels

    if state == "pending" and present:
        with database.transaction(write=True) as db:
            db.execute("UPDATE trello_done_label_ownership SET state='uncertain', updated_at=? "
                       "WHERE card_id=? AND label_name=?", (utc_now(), card.id, FORMAT_ERROR_LABEL))
        state = "uncertain"
    if state == "uncertain" and present:
        logger.warning("Trello Done format label ownership uncertain card_id=%s; inspect before removal", card.id)
        return

    if invalid and not present:
        with database.transaction(write=True) as db:
            db.execute(
                "INSERT INTO trello_done_label_ownership (card_id, label_name, state, updated_at) "
                "VALUES (?, ?, 'pending', ?) "
                "ON CONFLICT(card_id, label_name) DO UPDATE SET state='pending', updated_at=excluded.updated_at",
                (card.id, FORMAT_ERROR_LABEL, utc_now()),
            )
        try:
            added = board.add_label_if_absent(card.id, FORMAT_ERROR_LABEL)
            changed = False
            if added:
                latest = board.card(card.id)
                changed = latest.list_name != "Done" or _digest(latest) != digest
        except (TrelloError, ValueError, OSError, requests.RequestException):
            with database.transaction(write=True) as db:
                db.execute("UPDATE trello_done_label_ownership SET state='uncertain', updated_at=? "
                           "WHERE card_id=? AND label_name=?", (utc_now(), card.id, FORMAT_ERROR_LABEL))
            logger.error("Trello Done format label update failed card_id=%s label=%s", card.id, FORMAT_ERROR_LABEL)
            raise
        with database.transaction(write=True) as db:
            if added:
                db.execute("UPDATE trello_done_label_ownership SET state=?, updated_at=? "
                           "WHERE card_id=? AND label_name=?",
                           ("uncertain" if changed else "owned", utc_now(), card.id, FORMAT_ERROR_LABEL))
            else:
                db.execute("DELETE FROM trello_done_label_ownership WHERE card_id=? AND label_name=?",
                           (card.id, FORMAT_ERROR_LABEL))
        if changed:
            request_done_sync(database)
            logger.warning("Trello Done format label ownership uncertain after card change card_id=%s", card.id)
        if added:
            logger.info("Trello Done format label added card_id=%s label=%s", card.id, FORMAT_ERROR_LABEL)
    elif not invalid and state:
        if state == "owned" and present:
            with database.transaction(write=True) as db:
                claimed = db.execute(
                    "UPDATE trello_done_label_ownership SET state='pending', updated_at=? "
                    "WHERE card_id=? AND label_name=? AND state='owned'",
                    (utc_now(), card.id, FORMAT_ERROR_LABEL),
                ).rowcount
            if not claimed:
                logger.info("Trello Done format label removal skipped after ownership changed card_id=%s", card.id)
                return
            try:
                board.update_labels(card.id, remove=(FORMAT_ERROR_LABEL,))
            except (TrelloError, ValueError, OSError, requests.RequestException):
                with database.transaction(write=True) as db:
                    db.execute("UPDATE trello_done_label_ownership SET state='uncertain', updated_at=? "
                               "WHERE card_id=? AND label_name=?", (utc_now(), card.id, FORMAT_ERROR_LABEL))
                logger.error("Trello Done format label removal uncertain card_id=%s label=%s",
                             card.id, FORMAT_ERROR_LABEL)
                raise
            logger.info("Trello Done format label removed card_id=%s label=%s", card.id, FORMAT_ERROR_LABEL)
        with database.transaction(write=True) as db:
            db.execute("DELETE FROM trello_done_label_ownership WHERE card_id=? AND label_name=?",
                       (card.id, FORMAT_ERROR_LABEL))


def sync_done_cards(index: SearchIndex, database: Database, board: TrelloClient,
                    *, comments_enabled: bool) -> tuple[int, int]:
    logger.info("Trello Done synchronization started")
    cards = board.cards_in_list("Done")
    if len({card.id for card in cards}) != len(cards):
        raise TrelloError("Trello Done list contains duplicate cards")
    valid, invalid = [], []
    for card in cards:
        digest = _digest(card)
        try:
            ticket = parse_ticket(card.name, card.desc, trello=True)
        except GitHubTicketFormatError as exc:
            invalid.append((card, digest, str(exc).replace("GitHub issue", "Trello card")))
            logger.warning("Trello Done card format invalid card_id=%s reason=%s",
                           card.id, str(exc).replace("GitHub issue", "Trello card"))
            continue
        if not card.url:
            raise TrelloError("A Done card has no URL")
        source = TRELLO_SOURCE + card.id
        chunks = [
            chunk.model_copy(update={"issue_url": card.url, "ticket_platform": "trello"})
            for chunk in chunk_stories([ticket], source=source, content_hash=digest)
        ]
        for chunk in chunks:
            refuse_held_out(chunk.source, chunk.text)
        valid.append((card, source, digest, chunks))
    index.prepare()
    for _, source, digest, chunks in valid:
        index.upsert(chunks)
        index.retire(source, digest[:12])
    active = {source for _, source, _, _ in valid}
    for source in index.sources((ChunkKind.STORY, ChunkKind.CRITERION)):
        if source.startswith(TRELLO_SOURCE) and source not in active:
            index.mark_deleted(source)
    if invalid and comments_enabled:
        current = {card.id: card for card in board.cards_in_list("Done")}
        for card, digest, reason in invalid:
            if card.id not in current or _digest(current[card.id]) != digest:
                request_done_sync(database)
                continue
            with database.transaction(write=True) as db:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO trello_done_format_warnings "
                    "(card_id, content_hash, state, updated_at) VALUES (?, ?, 'posting', ?)",
                    (card.id, digest, utc_now()),
                ).rowcount
            if not inserted:
                continue
            message = render_done_format_comment(reason, digest).replace("Issue title", "Card title")
            try:
                board.add_comment(card.id, message)
            except (TrelloError, ValueError, OSError, requests.RequestException):
                with database.transaction(write=True) as db:
                    db.execute(
                        "UPDATE trello_done_format_warnings SET state='uncertain', updated_at=? "
                        "WHERE card_id=? AND content_hash=?", (utc_now(), card.id, digest)
                    )
                logger.error("Trello Done format comment uncertain card_id=%s", card.id)
            else:
                with database.transaction(write=True) as db:
                    db.execute(
                        "UPDATE trello_done_format_warnings SET state='posted', updated_at=? "
                        "WHERE card_id=? AND content_hash=?", (utc_now(), card.id, digest)
                    )
                logger.info("Trello Done format comment posted card_id=%s", card.id)
    for card, digest, _ in invalid:
        _format_label(database, board, card, digest, invalid=True)
    with database.transaction() as db:
        tracked = {row["card_id"] for row in db.execute(
            "SELECT card_id FROM trello_done_label_ownership WHERE label_name=?", (FORMAT_ERROR_LABEL,)
        )}
    for card, _, digest, _ in valid:
        if card.id in tracked:
            _format_label(database, board, card, digest, invalid=False)
    logger.info("Trello Done synchronization completed valid=%s invalid=%s", len(valid), len(invalid))
    return len(valid), len(invalid)


def sync_from_env(database: Database) -> tuple[int, int]:
    from backend.api.assistant_api.core.clients import create_meili_client
    from backend.api.assistant_api.rag.index import MeilisearchIndex

    settings = Settings.from_env()
    if not settings.trello_enabled or not settings.rag_enabled:
        raise ValueError("Trello Done synchronization requires TRELLO_ENABLED and RAG_ENABLED")
    board = TrelloClient(settings.trello_api_key.get_secret_value(),
                         settings.trello_token.get_secret_value(), settings.trello_board_id)
    path = settings.database_path.with_name(settings.database_path.name + ".trello-done-sync.lock")
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return sync_done_cards(MeilisearchIndex(create_meili_client(), settings.meili_index), database,
                               board, comments_enabled=settings.trello_review_comment_enabled)


class TrelloDoneWorker:
    def __init__(self, database: Database, database_path):
        self._database = database
        self._lock_path = database_path.with_name(database_path.name + ".trello-done.lock")
        self._sync_lock_path = database_path.with_name(database_path.name + ".trello-done-sync.lock")
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="trello-done-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            logger.warning("Trello Done worker is still processing during shutdown")

    def _run(self) -> None:
        with self._lock_path.open("a") as lock:
            while not self._stop.is_set():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self._stop.wait(2)
            else:
                return
            with self._sync_lock_path.open("a") as sync_lock:
                fcntl.flock(sync_lock, fcntl.LOCK_EX)
                with self._database.transaction(write=True) as db:
                    db.execute("UPDATE trello_done_format_warnings SET state='uncertain', updated_at=? "
                               "WHERE state='posting'", (utc_now(),))
            next_sync = 0.0
            while not self._stop.is_set():
                try:
                    with self._database.transaction() as db:
                        row = db.execute("SELECT requested, completed FROM trello_done_sync WHERE id=1").fetchone()
                    requested, completed = (row["requested"], row["completed"]) if row else (0, 0)
                    if requested > completed or time.monotonic() >= next_sync:
                        sync_from_env(self._database)
                        with self._database.transaction(write=True) as db:
                            db.execute("UPDATE trello_done_sync SET completed=MAX(completed, ?) WHERE id=1",
                                       (requested,))
                        next_sync = time.monotonic() + 3600
                    self._stop.wait(2)
                except (TrelloError, HeldOutDocument, IndexingError, ValueError, OSError, requests.RequestException,
                        MeilisearchError, sqlite3.Error) as exc:
                    logger.error("Trello Done synchronization failed error_type=%s", type(exc).__name__)
                    self._stop.wait(60)
