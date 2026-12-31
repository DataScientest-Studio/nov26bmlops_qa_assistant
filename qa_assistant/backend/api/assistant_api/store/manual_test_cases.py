"""Durable queue and storage for Trello-generated, human-approved manual cases."""

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from backend.adapters.trello.models import BoardEvent
from backend.api.assistant_api.core.schemas import ManualTestCase
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.documents import utc_now

GENERATION_OUTCOMES = frozenset({
    "generated", "generated_with_warnings", "already_covered", "no_cases", "validation_failed",
    "missing_specification",
})


class CaseConflictError(ValueError):
    pass


class ManualTestCaseStore:
    def __init__(self, database: Database):
        self._database = database

    def flush(self) -> dict[str, int]:
        tables = {
            "cases": "manual_test_cases",
            "generation_jobs": "trello_test_case_jobs",
            "revisions": "manual_test_case_revisions",
            "links": "manual_test_case_links",
            "duplicate_reviews": "manual_test_case_duplicate_reviews",
            "index_jobs": "manual_test_case_index_jobs",
            "id_sequence": "manual_test_case_id_sequence",
            "label_requests": "manual_test_case_label_requests",
        }
        with self._database.transaction(write=True) as db:
            counts = {
                name: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for name, table in tables.items()
            }
            db.execute("DROP TRIGGER IF EXISTS manual_test_case_revisions_no_update")
            db.execute("DROP TRIGGER IF EXISTS manual_test_case_revisions_no_delete")
            for table in (
                "manual_test_case_duplicate_reviews",
                "manual_test_case_label_requests",
                "manual_test_case_links",
                "manual_test_case_index_jobs",
                "manual_test_case_revisions",
                "manual_test_cases",
                "trello_test_case_jobs",
                "manual_test_case_id_sequence",
            ):
                db.execute(f"DELETE FROM {table}")
            db.execute(
                "CREATE TRIGGER manual_test_case_revisions_no_update "
                "BEFORE UPDATE ON manual_test_case_revisions "
                "BEGIN SELECT RAISE(ABORT, 'manual test case revisions are immutable'); END"
            )
            db.execute(
                "CREATE TRIGGER manual_test_case_revisions_no_delete "
                "BEFORE DELETE ON manual_test_case_revisions "
                "BEGIN SELECT RAISE(ABORT, 'manual test case revisions are immutable'); END"
            )
        return counts

    def enqueue(self, event: BoardEvent) -> str:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            row = db.execute(
                "SELECT card_id, state FROM trello_test_case_jobs WHERE action_id=?",
                (event.action_id,),
            ).fetchone()
            if row:
                if row["card_id"] != event.card_id:
                    raise CaseConflictError("Trello action ID conflicts with an existing card")
                if row["state"] == "failed":
                    db.execute(
                        "UPDATE trello_test_case_jobs SET state='pending', error_type=NULL, "
                        "generation_outcome='generated', warnings_json='[]', updated_at=? "
                        "WHERE action_id=?",
                        (now, event.action_id),
                    )
                    return "requeued"
                return row["state"]
            db.execute(
                "INSERT INTO trello_test_case_jobs "
                "(action_id, card_id, member, state, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?, ?)",
                (event.action_id, event.card_id, event.member, now, now),
            )
        return "queued"

    def recover(self) -> None:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            db.execute(
                "UPDATE trello_test_case_jobs SET state='pending', updated_at=? WHERE state='processing'",
                (now,),
            )
            db.execute(
                "UPDATE trello_test_case_jobs SET state='uncertain', updated_at=? "
                "WHERE state='commenting'",
                (now,),
            )
            db.execute(
                "UPDATE trello_test_case_jobs SET state='uncertain', updated_at=? WHERE state='updating'",
                (now,),
            )
            db.execute(
                "UPDATE manual_test_case_index_jobs SET state='pending', updated_at=? "
                "WHERE state='indexing'",
                (now,),
            )
            db.execute(
                "UPDATE manual_test_cases SET index_state='pending', index_error_type=NULL "
                "WHERE index_state='indexing'",
            )

    def claim(self) -> tuple[dict[str, Any], str] | None:
        transitions = {
            "pending": "processing",
            "ready_comment": "commenting",
            "ready_update": "updating",
        }
        with self._database.transaction(write=True) as db:
            row = db.execute(
                "SELECT * FROM trello_test_case_jobs "
                "WHERE state IN ('ready_update', 'ready_comment', 'pending') "
                "ORDER BY CASE state WHEN 'ready_update' THEN 0 "
                "WHEN 'ready_comment' THEN 1 ELSE 2 END, rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            job = dict(row)
            state = transitions[job["state"]]
            db.execute(
                "UPDATE trello_test_case_jobs SET state=?, updated_at=? WHERE action_id=?",
                (state, utc_now(), job["action_id"]),
            )
        return job, state

    def update_job(self, action_id: str, state: str, **fields: str | None) -> None:
        allowed = {"comment", "questions_json", "error_type", "ticket_id", "generation_outcome"}
        if set(fields) - allowed:
            raise ValueError("Invalid manual test case job field")
        columns = ["state=?", "updated_at=?"] + [f"{name}=?" for name in fields]
        with self._database.transaction(write=True) as db:
            db.execute(
                f"UPDATE trello_test_case_jobs SET {', '.join(columns)} WHERE action_id=?",
                (state, utc_now(), *fields.values(), action_id),
            )

    def newer_exists(self, action_id: str, card_id: str) -> bool:
        with self._database.transaction() as db:
            return db.execute(
                "SELECT 1 FROM trello_test_case_jobs WHERE card_id=? AND rowid > "
                "(SELECT rowid FROM trello_test_case_jobs WHERE action_id=?) LIMIT 1",
                (card_id, action_id),
            ).fetchone() is not None

    def save_generation(
        self,
        action_id: str,
        ticket_id: str,
        cases: Sequence[ManualTestCase],
        questions: Sequence[str],
        *,
        outcome: str = "generated",
        warnings: Sequence[str] = (),
    ) -> str:
        if outcome not in GENERATION_OUTCOMES:
            raise ValueError("Invalid manual test case generation outcome.")
        now = utc_now()
        case_count = len(cases)
        if outcome == "already_covered":
            comment = (
                f"QA Assistant: approved test cases already cover all acceptance criteria "
                f"for {ticket_id}; no new draft was created."
            )
        elif outcome == "validation_failed":
            comment = (
                f"QA Assistant: manual test case generation failed ticket-scope validation for "
                f"{ticket_id}; no drafts were created."
            )
        elif outcome == "missing_specification":
            comment = (
                f"QA Assistant: no referenced specification passages were available for "
                f"{ticket_id}; no drafts were created."
            )
        elif case_count == 0:
            comment = (
                "QA Assistant: no manual test cases were generated. Review the open questions "
                "in the Streamlit Test Cases page."
            )
        else:
            plural = "case" if case_count == 1 else "cases"
            comment = (
                f"QA Assistant: {case_count} manual test {plural} are ready for QA review in "
                "the Streamlit Test Cases page."
            )
        if warnings:
            heading = "Action required" if outcome == "missing_specification" else "Validation exclusions"
            comment = f"{comment}\n\n{heading}:"
            suffix = "\nFull warnings are available in the Streamlit Test Cases page."
            reserved = len(f"\n- {len(warnings)} additional warning(s) omitted.")
            warning_lines = []
            used = len(comment) + len(suffix) + reserved
            for warning in warnings:
                line = f"\n- {warning[:300]}{'...' if len(warning) > 300 else ''}"
                if used + len(line) > 15_000:
                    break
                warning_lines.append(line)
                used += len(line)
            omitted = len(warnings) - len(warning_lines)
            comment += "".join(warning_lines)
            if omitted:
                comment += f"\n- {omitted} additional warning(s) omitted."
            comment += suffix
        with self._database.transaction(write=True) as db:
            job = db.execute(
                "SELECT card_id, state FROM trello_test_case_jobs WHERE action_id=?",
                (action_id,),
            ).fetchone()
            if job is None:
                raise ValueError("Manual test case job does not exist")
            if job["state"] != "processing":
                raise CaseConflictError("Manual test case generation job is no longer active.")
            existing_ids = [
                row["case_id"]
                for row in db.execute(
                    "SELECT case_id FROM manual_test_cases "
                    "WHERE source_action_id=? ORDER BY rowid",
                    (action_id,),
                ).fetchall()
            ]
            for index, case in enumerate(cases, start=1):
                payload = case.model_dump(mode="json")
                encoded = _canonical_json(payload)
                if index <= len(existing_ids):
                    case_id = existing_ids[index - 1]
                else:
                    sequence = db.execute(
                        "SELECT next_value FROM manual_test_case_id_sequence WHERE id=1"
                    ).fetchone()
                    if sequence is None:
                        next_value = 1
                        db.execute(
                            "INSERT INTO manual_test_case_id_sequence (id, next_value) VALUES (1, 2)"
                        )
                    else:
                        next_value = sequence["next_value"]
                        db.execute(
                            "UPDATE manual_test_case_id_sequence SET next_value=? WHERE id=1",
                            (next_value + 1,),
                        )
                    case_id = f"TC-{next_value:02d}"
                content_hash = hashlib.sha256(encoded.encode()).hexdigest()
                db.execute(
                    "INSERT OR IGNORE INTO manual_test_cases "
                    "(case_id, source_action_id, source_card_id, ticket_id, status, payload_json, "
                    "revision, content_hash, index_state, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'draft', ?, 1, ?, 'not_indexed', ?, ?)",
                    (
                        case_id, action_id, job["card_id"], ticket_id, encoded, content_hash, now, now,
                    ),
                )
                db.execute(
                    "INSERT OR IGNORE INTO manual_test_case_revisions "
                    "(case_id, revision, payload_json, actor, created_at) "
                    "VALUES (?, 1, ?, 'QA Assistant', ?)",
                    (case_id, encoded, now),
                )
            db.execute(
                "UPDATE trello_test_case_jobs SET state='ready_comment', ticket_id=?, comment=?, "
                "questions_json=?, warnings_json=?, generation_outcome=?, updated_at=? "
                "WHERE action_id=? AND state='processing'",
                (
                    ticket_id, comment, _canonical_json(list(questions)),
                    _canonical_json(list(warnings)), outcome, now, action_id,
                ),
            )
        return comment

    def list_cases(self, status: str | None = None) -> list[dict[str, Any]]:
        query = (
            "SELECT c.*, j.questions_json FROM manual_test_cases c "
            "JOIN trello_test_case_jobs j ON j.action_id=c.source_action_id"
        )
        params: tuple[Any, ...] = ()
        if status:
            query += " WHERE c.status=?"
            params = (status,)
        query += " ORDER BY c.created_at DESC, c.case_id"
        with self._database.transaction() as db:
            rows = db.execute(query, params).fetchall()
            links = db.execute(
                "SELECT case_id, ticket_id, card_id, linked_by, created_at "
                "FROM manual_test_case_links ORDER BY created_at, ticket_id"
            ).fetchall()
        linked_tickets: dict[str, list[dict[str, Any]]] = {}
        for link in links:
            linked_tickets.setdefault(link["case_id"], []).append(
                {
                    "ticket_id": link["ticket_id"],
                    "card_id": link["card_id"],
                    "linked_by": link["linked_by"],
                    "created_at": link["created_at"],
                }
            )
        cases = [_case_row(row) for row in rows]
        for item in cases:
            item["linked_tickets"] = linked_tickets.get(item["case_id"], [])
            if item.get("duplicate_of"):
                item["duplicate_case"] = self.get_case(item["duplicate_of"])
        return cases

    def list_generations(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._database.transaction() as db:
            rows = db.execute(
                "SELECT j.action_id, j.card_id, COALESCE(j.ticket_id, MAX(c.ticket_id)) AS ticket_id, "
                "j.state, j.error_type, j.generation_outcome, j.comment, j.questions_json, j.warnings_json, "
                "j.created_at, j.updated_at, "
                "COUNT(CASE WHEN c.status!='linked' THEN 1 END) AS case_count, "
                "COUNT(CASE WHEN c.status='linked' THEN 1 END) AS linked_count "
                "FROM trello_test_case_jobs j LEFT JOIN manual_test_cases c "
                "ON c.source_action_id=j.action_id GROUP BY j.action_id "
                "ORDER BY j.created_at DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [
            {**dict(row), "questions": json.loads(row["questions_json"]),
             "warnings": json.loads(row["warnings_json"])}
            for row in rows
        ]

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        with self._database.transaction() as db:
            row = db.execute(
                "SELECT c.*, j.questions_json FROM manual_test_cases c "
                "JOIN trello_test_case_jobs j ON j.action_id=c.source_action_id WHERE c.case_id=?",
                (case_id,),
            ).fetchone()
            links = db.execute(
                "SELECT ticket_id, card_id, linked_by, created_at "
                "FROM manual_test_case_links WHERE case_id=? ORDER BY created_at, ticket_id",
                (case_id,),
            ).fetchall()
        if row is None:
            return None
        result = _case_row(row)
        result["linked_tickets"] = [dict(link) for link in links]
        duplicate_of = result.get("duplicate_of")
        if duplicate_of:
            result["duplicate_case"] = self.get_case(duplicate_of)
        return result

    def update_draft(
        self,
        case_id: str,
        case: ManualTestCase,
        actor: str,
        expected_revision: int,
    ) -> dict[str, Any]:
        now = utc_now()
        payload = _canonical_json(case.model_dump(mode="json"))
        content_hash = hashlib.sha256(payload.encode()).hexdigest()
        with self._database.transaction(write=True) as db:
            row = db.execute(
                "SELECT status, revision FROM manual_test_cases WHERE case_id=?",
                (case_id,),
            ).fetchone()
            if row is None:
                raise KeyError(case_id)
            if row["status"] != "draft" or row["revision"] != expected_revision:
                raise CaseConflictError("The draft changed or is no longer editable; reload it.")
            revision = expected_revision + 1
            db.execute(
                "UPDATE manual_test_cases SET payload_json=?, revision=?, content_hash=?, updated_at=? "
                "WHERE case_id=?",
                (payload, revision, content_hash, now, case_id),
            )
            db.execute(
                "INSERT INTO manual_test_case_revisions "
                "(case_id, revision, payload_json, actor, created_at) VALUES (?, ?, ?, ?, ?)",
                (case_id, revision, payload, actor, now),
            )
        result = self.get_case(case_id)
        assert result is not None
        return result

    def approved_snapshot(self) -> tuple[str, list[dict[str, Any]]]:
        with self._database.transaction() as db:
            rows = db.execute(
                "SELECT case_id, payload_json, revision, content_hash, ticket_id "
                "FROM manual_test_cases WHERE status='approved' ORDER BY case_id"
            ).fetchall()
        snapshot = [
            {
                "case_id": row["case_id"],
                "case": json.loads(row["payload_json"]),
                "revision": row["revision"],
                "ticket_id": row["ticket_id"],
                "content_hash": row["content_hash"],
            }
            for row in rows
        ]
        version = hashlib.sha256(
            _canonical_json([(row["case_id"], row["revision"], row["content_hash"]) for row in snapshot]).encode()
        ).hexdigest()
        return version, snapshot

    def approved_cases_for_ticket(self, ticket_id: str) -> list[dict[str, Any]]:
        """Approved cases of the ticket, each with the criterion texts it was accepted for."""
        with self._database.transaction() as db:
            rows = db.execute(
                "SELECT c.case_id, c.payload_json, c.revision, c.content_hash, c.ticket_id "
                "FROM manual_test_cases c WHERE c.status='approved' AND (c.ticket_id=? OR "
                "EXISTS (SELECT 1 FROM manual_test_case_links l "
                "WHERE l.case_id=c.case_id AND l.ticket_id=?)) ORDER BY c.case_id",
                (ticket_id, ticket_id),
            ).fetchall()
            links = db.execute(
                "SELECT case_id, covers_json FROM manual_test_case_links WHERE ticket_id=?",
                (ticket_id,),
            ).fetchall()
        # A link made before covered texts were recorded counts for the case's own text.
        linked = {link["case_id"]: json.loads(link["covers_json"]) for link in links}
        result = []
        for row in rows:
            case = json.loads(row["payload_json"])
            own = [case["criterion"]] if row["ticket_id"] == ticket_id else []
            covered = linked.get(row["case_id"])
            if covered is not None and not covered:
                covered = [case["criterion"]]
            result.append(
                {
                    "case_id": row["case_id"],
                    "case": case,
                    "revision": row["revision"],
                    "ticket_id": row["ticket_id"],
                    "content_hash": row["content_hash"],
                    "covers": own + (covered or []),
                }
            )
        return result

    def review_status(self, ticket_id: str) -> dict[str, list[str]]:
        """What still stands between the ticket's cases and test generation."""
        linked = (
            "(ticket_id=? OR EXISTS (SELECT 1 FROM manual_test_case_links l "
            "WHERE l.case_id=manual_test_cases.case_id AND l.ticket_id=?))"
        )
        with self._database.transaction() as db:
            drafts = db.execute(
                "SELECT case_id FROM manual_test_cases "
                "WHERE status='draft' AND ticket_id=? ORDER BY case_id",
                (ticket_id,),
            ).fetchall()
            approved = db.execute(
                "SELECT case_id, index_state FROM manual_test_cases "
                f"WHERE status='approved' AND {linked} ORDER BY case_id",
                (ticket_id, ticket_id),
            ).fetchall()
        return {
            "drafts": [row["case_id"] for row in drafts],
            "indexing": [
                row["case_id"] for row in approved
                if row["index_state"] not in ("indexed", "failed")
            ],
            "failed": [row["case_id"] for row in approved if row["index_state"] == "failed"],
        }

    def reject(self, case_id: str, actor: str, expected_revision: int) -> dict[str, Any]:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            row = db.execute(
                "SELECT status, revision, source_card_id, ticket_id FROM manual_test_cases "
                "WHERE case_id=?",
                (case_id,),
            ).fetchone()
            if row is None:
                raise KeyError(case_id)
            if row["status"] != "draft" or row["revision"] != expected_revision:
                raise CaseConflictError("The case changed or is no longer awaiting review; reload it.")
            db.execute(
                "UPDATE manual_test_cases SET status='rejected', rejected_by=?, updated_at=? "
                "WHERE case_id=?",
                (actor, now, case_id),
            )
            db.execute(
                "DELETE FROM manual_test_case_duplicate_reviews WHERE case_id=?",
                (case_id,),
            )
            _request_label_check(db, row["source_card_id"], row["ticket_id"])
        result = self.get_case(case_id)
        assert result is not None
        return result

    def outcome_counts(self) -> dict[str, int]:
        """What reviewers did with the generated cases. An edit raises the revision."""
        with self._database.transaction() as db:
            rows = db.execute(
                "SELECT status, revision > 1 AS edited, COUNT(*) AS n "
                "FROM manual_test_cases GROUP BY status, edited"
            ).fetchall()
        counts = dict.fromkeys(
            ("proposed", "approved_unchanged", "approved_edited", "linked_duplicate",
             "rejected", "not_approved"), 0
        )
        for row in rows:
            key = {
                "approved": "approved_edited" if row["edited"] else "approved_unchanged",
                "linked": "linked_duplicate",
                "rejected": "rejected",
                "draft": "not_approved",
            }[row["status"]]
            counts[key] += row["n"]
            counts["proposed"] += row["n"]
        return counts

    def label_requests(self) -> list[dict[str, str]]:
        """Cards whose approved cases changed since their label was last checked."""
        with self._database.transaction() as db:
            rows = db.execute(
                "SELECT card_id, ticket_id FROM manual_test_case_label_requests ORDER BY rowid"
            ).fetchall()
        return [dict(row) for row in rows]

    def finish_label_request(self, card_id: str) -> None:
        with self._database.transaction(write=True) as db:
            db.execute("DELETE FROM manual_test_case_label_requests WHERE card_id=?", (card_id,))

    def unindexed_approved_count(self) -> int:
        with self._database.transaction() as db:
            row = db.execute(
                "SELECT COUNT(*) AS count FROM manual_test_cases "
                "WHERE status='approved' AND index_state!='indexed'"
            ).fetchone()
        return int(row["count"])

    def record_duplicate_review(
        self,
        case_id: str,
        actor: str,
        expected_revision: int,
        pool_version: str,
        matches: Sequence[dict[str, str]],
    ) -> None:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            row = db.execute(
                "SELECT status, revision FROM manual_test_cases WHERE case_id=?",
                (case_id,),
            ).fetchone()
            if row is None:
                raise KeyError(case_id)
            if row["status"] != "draft" or row["revision"] != expected_revision:
                raise CaseConflictError("The draft changed during duplicate checking; reload it.")
            current_version, _ = _approved_snapshot(db)
            if current_version != pool_version:
                raise CaseConflictError("The approved case pool changed during duplicate checking.")
            db.execute(
                "INSERT INTO manual_test_case_duplicate_reviews "
                "(case_id, revision, pool_version, actor, matches_json, checked_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(case_id) DO UPDATE SET "
                "revision=excluded.revision, pool_version=excluded.pool_version, "
                "actor=excluded.actor, matches_json=excluded.matches_json, checked_at=excluded.checked_at",
                (case_id, expected_revision, pool_version, actor, _canonical_json(list(matches)), now),
            )

    def approve(
        self,
        case_id: str,
        actor: str,
        expected_revision: int,
        reviewed_pool_version: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            row = db.execute(
                "SELECT status, revision, source_card_id, ticket_id FROM manual_test_cases "
                "WHERE case_id=?",
                (case_id,),
            ).fetchone()
            if row is None:
                raise KeyError(case_id)
            if row["status"] != "draft" or row["revision"] != expected_revision:
                raise CaseConflictError("The case changed or is no longer awaiting approval; reload it.")
            if reviewed_pool_version is not None:
                version, _ = _approved_snapshot(db)
                if version != reviewed_pool_version:
                    raise CaseConflictError("The approved case pool changed; check similar cases again.")
                duplicate_review = db.execute(
                    "SELECT revision, pool_version, actor FROM manual_test_case_duplicate_reviews "
                    "WHERE case_id=?",
                    (case_id,),
                ).fetchone()
                if (
                    duplicate_review is None
                    or duplicate_review["revision"] != expected_revision
                    or duplicate_review["pool_version"] != reviewed_pool_version
                    or duplicate_review["actor"] != actor
                ):
                    raise CaseConflictError("The duplicate check is outdated; check similar cases again.")
            changed = db.execute(
                "UPDATE manual_test_cases SET status='approved', approved_by=?, index_state='pending', "
                "index_error_type=NULL, updated_at=? WHERE case_id=? AND status='draft' AND revision=?",
                (actor, now, case_id, expected_revision),
            ).rowcount
            if changed != 1:
                raise CaseConflictError("The case changed while it was being approved; reload it.")
            db.execute(
                "DELETE FROM manual_test_case_duplicate_reviews WHERE case_id=?",
                (case_id,),
            )
            db.execute(
                "INSERT INTO manual_test_case_index_jobs (case_id, state, updated_at) "
                "VALUES (?, 'pending', ?) ON CONFLICT(case_id) DO UPDATE SET "
                "state='pending', error_type=NULL, updated_at=excluded.updated_at",
                (case_id, now),
            )
            _request_label_check(db, row["source_card_id"], row["ticket_id"])
        result = self.get_case(case_id)
        assert result is not None
        return result

    def link_duplicate(
        self,
        case_id: str,
        target_case_id: str,
        actor: str,
        expected_revision: int,
        reviewed_pool_version: str,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            draft = db.execute(
                "SELECT status, revision, source_card_id, ticket_id, payload_json "
                "FROM manual_test_cases WHERE case_id=?",
                (case_id,),
            ).fetchone()
            target = db.execute(
                "SELECT status, ticket_id FROM manual_test_cases WHERE case_id=?",
                (target_case_id,),
            ).fetchone()
            if draft is None or target is None:
                raise KeyError(case_id if draft is None else target_case_id)
            if draft["status"] != "draft" or draft["revision"] != expected_revision:
                raise CaseConflictError("The case changed or is no longer awaiting review; reload it.")
            if target["status"] != "approved" or target_case_id == case_id:
                raise ValueError("The selected duplicate must be a different approved case.")
            if draft["ticket_id"] == target["ticket_id"]:
                raise ValueError("Cases from the same ticket cannot be linked to each other.")
            version, _ = _approved_snapshot(db)
            if version != reviewed_pool_version:
                raise CaseConflictError("The approved case pool changed; check similar cases again.")
            duplicate_review = db.execute(
                "SELECT revision, pool_version, actor, matches_json "
                "FROM manual_test_case_duplicate_reviews WHERE case_id=?",
                (case_id,),
            ).fetchone()
            if (
                duplicate_review is None
                or duplicate_review["revision"] != expected_revision
                or duplicate_review["pool_version"] != reviewed_pool_version
                or duplicate_review["actor"] != actor
                or target_case_id not in {
                    item["case_id"] for item in json.loads(duplicate_review["matches_json"])
                }
            ):
                raise CaseConflictError("Select a duplicate from the current duplicate-check results.")
            previous = db.execute(
                "SELECT covers_json FROM manual_test_case_links WHERE case_id=? AND card_id=?",
                (target_case_id, draft["source_card_id"]),
            ).fetchone()
            covers = json.loads(previous["covers_json"]) if previous else []
            covers.append(json.loads(draft["payload_json"])["criterion"])
            db.execute(
                "INSERT INTO manual_test_case_links "
                "(case_id, ticket_id, card_id, linked_by, created_at, covers_json) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(case_id, card_id) "
                "DO UPDATE SET covers_json=excluded.covers_json",
                (target_case_id, draft["ticket_id"], draft["source_card_id"], actor, now,
                 _canonical_json(list(dict.fromkeys(covers)))),
            )
            _request_label_check(db, draft["source_card_id"], draft["ticket_id"])
            db.execute(
                "UPDATE manual_test_cases SET status='linked', duplicate_of=?, updated_at=? "
                "WHERE case_id=? AND status='draft' AND revision=?",
                (target_case_id, now, case_id, expected_revision),
            )
            db.execute(
                "DELETE FROM manual_test_case_duplicate_reviews WHERE case_id=?",
                (case_id,),
            )
        result = self.get_case(case_id)
        assert result is not None
        return result

    def claim_index_job(self) -> dict[str, Any] | None:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            row = db.execute(
                "SELECT j.case_id, c.source_card_id, c.ticket_id, c.payload_json, c.revision, "
                "c.content_hash FROM manual_test_case_index_jobs j "
                "JOIN manual_test_cases c ON c.case_id=j.case_id "
                "WHERE j.state='pending' AND c.status='approved' "
                "ORDER BY j.updated_at, j.case_id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE manual_test_case_index_jobs SET state='indexing', error_type=NULL, updated_at=? "
                "WHERE case_id=?",
                (now, row["case_id"]),
            )
            db.execute(
                "UPDATE manual_test_cases SET index_state='indexing', index_error_type=NULL, updated_at=? "
                "WHERE case_id=?",
                (now, row["case_id"]),
            )
            return {**dict(row), "case": json.loads(row["payload_json"])}

    def update_index_job(self, case_id: str, state: str, error_type: str | None = None) -> None:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            db.execute(
                "UPDATE manual_test_case_index_jobs SET state=?, error_type=?, updated_at=? WHERE case_id=?",
                (state, error_type, now, case_id),
            )
            db.execute(
                "UPDATE manual_test_cases SET index_state=?, index_error_type=?, updated_at=? WHERE case_id=?",
                (state, error_type, now, case_id),
            )
            # Every card waiting for this case is checked again.
            for row in db.execute(
                "SELECT source_card_id AS card_id, ticket_id FROM manual_test_cases WHERE case_id=? "
                "UNION SELECT card_id, ticket_id FROM manual_test_case_links WHERE case_id=?",
                (case_id, case_id),
            ).fetchall():
                _request_label_check(db, row["card_id"], row["ticket_id"])

    def retry_index(self, case_id: str) -> bool:
        now = utc_now()
        with self._database.transaction(write=True) as db:
            changed = db.execute(
                "UPDATE manual_test_case_index_jobs SET state='pending', error_type=NULL, updated_at=? "
                "WHERE case_id=? AND state='failed'",
                (now, case_id),
            ).rowcount
            if changed:
                db.execute(
                    "UPDATE manual_test_cases SET index_state='pending', index_error_type=NULL, updated_at=? "
                    "WHERE case_id=?",
                    (now, case_id),
                )
        return bool(changed)


def _request_label_check(db, card_id: str, ticket_id: str) -> None:
    db.execute(
        "INSERT OR REPLACE INTO manual_test_case_label_requests (card_id, ticket_id) VALUES (?, ?)",
        (card_id, ticket_id),
    )


def _approved_snapshot(db) -> tuple[str, list[dict[str, Any]]]:
    rows = db.execute(
        "SELECT case_id, payload_json, revision, content_hash, ticket_id "
        "FROM manual_test_cases WHERE status='approved' ORDER BY case_id"
    ).fetchall()
    snapshot = [
        {
            "case_id": row["case_id"],
            "case": json.loads(row["payload_json"]),
            "revision": row["revision"],
            "ticket_id": row["ticket_id"],
            "content_hash": row["content_hash"],
        }
        for row in rows
    ]
    version = hashlib.sha256(
        _canonical_json([(row["case_id"], row["revision"], row["content_hash"]) for row in snapshot]).encode()
    ).hexdigest()
    return version, snapshot


def _case_row(row) -> dict[str, Any]:
    result = dict(row)
    result["case"] = json.loads(result.pop("payload_json"))
    result["questions"] = json.loads(result.pop("questions_json"))
    return result


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
