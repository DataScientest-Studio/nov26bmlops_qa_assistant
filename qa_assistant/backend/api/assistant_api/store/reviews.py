"""Durable review records and their state transitions."""

from backend.api.assistant_api.domain.models import (
    Report,
    Review,
    ReviewEvent,
    ReviewStatus,
    check_transition,
)
from backend.api.assistant_api.store.database import Database


class IdempotencyConflict(Exception):
    pass


class ReviewStore:
    def __init__(self, database: Database):
        self._database = database

    def create(
        self,
        review_id: str,
        ticket_id: str,
        issue_number: int | None,
        requested_by: str,
        idempotency_key: str | None,
        at: str,
    ) -> tuple[Review, bool]:
        """Create a review, or return the one already created with this key."""
        with self._database.transaction(write=True) as db:
            if idempotency_key is not None:
                row = db.execute(
                    "SELECT id, ticket_id, issue_number FROM reviews "
                    "WHERE requested_by = ? AND idempotency_key = ?",
                    (requested_by, idempotency_key),
                ).fetchone()
                if row is not None:
                    if (row["ticket_id"], row["issue_number"]) != (
                        ticket_id,
                        issue_number,
                    ):
                        raise IdempotencyConflict(
                            "This idempotency key was used for a different request."
                        )
                    return self._load(db, row["id"]), False
            db.execute(
                "INSERT INTO reviews (id, ticket_id, issue_number, status, requested_by, "
                "idempotency_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    review_id,
                    ticket_id,
                    issue_number,
                    ReviewStatus.REQUESTED,
                    requested_by,
                    idempotency_key,
                    at,
                    at,
                ),
            )
            self._record(
                db, review_id, None, ReviewStatus.REQUESTED, "Review requested", at
            )
            return self._load(db, review_id), True

    def transition(
        self,
        review_id: str,
        current: ReviewStatus,
        new: ReviewStatus,
        reason: str,
        at: str,
        report: Report | None = None,
    ) -> bool:
        """Move a review only if it is still in the expected state."""
        check_transition(current, new)
        with self._database.transaction(write=True) as db:
            changed = db.execute(
                "UPDATE reviews SET status = ?, updated_at = ?, "
                "report = COALESCE(?, report) WHERE id = ? AND status = ?",
                (
                    new,
                    at,
                    report.model_dump_json() if report else None,
                    review_id,
                    current,
                ),
            ).rowcount
            if changed:
                self._record(db, review_id, current, new, reason, at)
            return bool(changed)

    def get(self, review_id: str) -> Review | None:
        with self._database.transaction() as db:
            return self._load(db, review_id)

    def recent(self, limit: int = 50) -> list[Review]:
        with self._database.transaction() as db:
            rows = db.execute(
                "SELECT id FROM reviews ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._load(db, row["id"]) for row in rows]

    @staticmethod
    def _record(db, review_id, current, new, reason, at) -> None:
        db.execute(
            "INSERT INTO review_events (review_id, from_status, to_status, reason, at) "
            "VALUES (?, ?, ?, ?, ?)",
            (review_id, current, new, reason, at),
        )

    @staticmethod
    def _load(db, review_id: str) -> Review | None:
        row = db.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
        if row is None:
            return None
        events = db.execute(
            "SELECT from_status, to_status, reason, at FROM review_events "
            "WHERE review_id = ? ORDER BY id",
            (review_id,),
        ).fetchall()
        return Review(
            id=row["id"],
            ticket_id=row["ticket_id"],
            issue_number=row["issue_number"],
            status=row["status"],
            requested_by=row["requested_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            report=Report.model_validate_json(row["report"]) if row["report"] else None,
            events=[ReviewEvent(**dict(event)) for event in events],
        )
