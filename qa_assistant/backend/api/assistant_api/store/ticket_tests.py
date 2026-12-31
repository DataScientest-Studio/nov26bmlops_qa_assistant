"""Stored jobs for the ticket test runs, so a restart neither loses nor repeats one."""

from typing import Any

from backend.adapters.trello.models import BoardEvent
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.documents import utc_now

OPEN_STATES = ("pending", "running", "ready_comment")


class TicketTestStore:
    def __init__(self, database: Database):
        self._database = database

    def enqueue(self, event: BoardEvent) -> str:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO ticket_test_runs "
                "(action_id, card_id, state, created_at, updated_at) VALUES (?, ?, 'pending', ?, ?)",
                (event.action_id, event.card_id, now, now),
            ).rowcount
        return "queued" if inserted else "duplicate"

    def open_jobs(self) -> list[dict[str, Any]]:
        """Jobs that still need work, least recently touched first."""
        marks = ",".join("?" for _ in OPEN_STATES)
        with self._database.transaction() as db:
            rows = db.execute(
                f"SELECT * FROM ticket_test_runs WHERE state IN ({marks}) "
                "ORDER BY updated_at, rowid",
                OPEN_STATES,
            ).fetchall()
        return [dict(row) for row in rows]

    def get(self, action_id: str) -> dict[str, Any] | None:
        with self._database.transaction() as db:
            row = db.execute(
                "SELECT * FROM ticket_test_runs WHERE action_id=?", (action_id,)
            ).fetchone()
        return dict(row) if row else None

    def update(self, action_id: str, state: str, **fields: Any) -> None:
        allowed = {
            "repo", "head_sha", "head_ref", "run_id", "run_url", "comment", "error_type",
            "dispatched_at",
        }
        if set(fields) - allowed:
            raise ValueError("Invalid ticket test run field")
        columns = ["state=?", "updated_at=?"] + [f"{name}=?" for name in fields]
        with self._database.transaction(write=True) as db:
            db.execute(
                f"UPDATE ticket_test_runs SET {', '.join(columns)} WHERE action_id=?",
                (state, utc_now(), *fields.values(), action_id),
            )

    def interrupted(self) -> list[dict[str, Any]]:
        """Jobs stopped while talking to GitHub or Trello."""
        with self._database.transaction() as db:
            rows = db.execute(
                "SELECT * FROM ticket_test_runs WHERE state IN ('dispatching', 'posting')"
            ).fetchall()
        return [dict(row) for row in rows]
