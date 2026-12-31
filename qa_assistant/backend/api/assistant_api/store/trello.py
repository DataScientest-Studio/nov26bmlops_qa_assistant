"""Trello actions that start test writing, kept until they are handled.

Trello may deliver one action more than once, and the service may restart while a
job is running; the stored action covers both.
"""

from datetime import datetime

from backend.api.assistant_api.store.database import Database


class TrelloActionStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    def enqueue(self, action_id: str, card_id: str, kind: str, at: datetime) -> bool:
        """Record the action; False when it was already recorded (a duplicate delivery)."""
        with self._database.transaction(write=True) as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO trello_actions "
                "(action_id, card_id, kind, status, received_at) VALUES (?, ?, ?, 'queued', ?)",
                (action_id, card_id, kind, at.isoformat()),
            )
            return cursor.rowcount == 1

    def unfinished(self) -> list[tuple[str, str]]:
        """(action id, card id) of jobs not finished, oldest first."""
        with self._database.transaction() as db:
            rows = db.execute(
                "SELECT action_id, card_id FROM trello_actions "
                "WHERE status IN ('queued', 'started') ORDER BY rowid"
            ).fetchall()
        return [(row["action_id"], row["card_id"]) for row in rows]

    def start(self, action_id: str) -> None:
        self.finish(action_id, "started")

    def finish(self, action_id: str, status: str, detail: str = "") -> None:
        with self._database.transaction(write=True) as db:
            db.execute(
                "UPDATE trello_actions SET status = ?, detail = ? WHERE action_id = ?",
                (status, detail[:500], action_id),
            )

    def status(self, action_id: str) -> str | None:
        with self._database.transaction() as db:
            row = db.execute(
                "SELECT status FROM trello_actions WHERE action_id = ?", (action_id,)
            ).fetchone()
        return row["status"] if row else None
