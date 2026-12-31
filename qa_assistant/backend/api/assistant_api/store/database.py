"""SQLite storage shared by the review workflow and document management."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    issue_number INTEGER,
    status TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    idempotency_key TEXT,
    report TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (requested_by, idempotency_key)
);
CREATE TABLE IF NOT EXISTS github_review_jobs (
    delivery_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'processing', 'completed', 'failed')),
    ticket TEXT,
    issue_number INTEGER,
    review_id TEXT,
    error_type TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS github_review_ticket_validations (
    delivery_id TEXT PRIMARY KEY REFERENCES github_review_jobs (delivery_id),
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS github_review_comments (
    review_id TEXT PRIMARY KEY REFERENCES reviews (id),
    delivery_id TEXT NOT NULL REFERENCES github_review_jobs (delivery_id),
    state TEXT NOT NULL CHECK (state IN ('pending', 'preparing', 'posting', 'posted', 'failed', 'uncertain')),
    comment_url TEXT,
    error_type TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS github_format_comments (
    delivery_id TEXT PRIMARY KEY REFERENCES github_review_jobs (delivery_id),
    issue_number INTEGER NOT NULL,
    reason TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'preparing', 'posting', 'posted', 'failed', 'uncertain', 'skipped')),
    comment_url TEXT,
    error_type TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS github_review_updates (
    delivery_id TEXT PRIMARY KEY REFERENCES github_review_jobs (delivery_id),
    label TEXT NOT NULL CHECK (label IN ('Needs Answers', 'AI Approved', 'Review Error')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'processing', 'applied', 'failed', 'skipped')),
    error_type TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS github_done_sync (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    requested INTEGER NOT NULL,
    completed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS github_done_format_warnings (
    issue_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('posting', 'posted', 'uncertain')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (issue_id, content_hash)
);
CREATE TABLE IF NOT EXISTS review_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id TEXT NOT NULL REFERENCES reviews (id),
    from_status TEXT,
    to_status TEXT NOT NULL,
    reason TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS citation_feedback (
    review_id TEXT NOT NULL REFERENCES reviews (id),
    target_type TEXT NOT NULL CHECK (target_type IN ('citation', 'evidence')),
    finding_index INTEGER NOT NULL,
    citation_index INTEGER NOT NULL CHECK (citation_index >= 0),
    target_hash TEXT NOT NULL,
    actor TEXT NOT NULL,
    helpful INTEGER NOT NULL CHECK (helpful IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((target_type = 'citation' AND finding_index = -1)
        OR (target_type = 'evidence' AND finding_index >= 0)),
    PRIMARY KEY (review_id, target_type, finding_index, citation_index, actor)
);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    doc_class TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS documents_active_source
    ON documents (source) WHERE status = 'active';
CREATE TABLE IF NOT EXISTS revisions (
    document_id TEXT NOT NULL REFERENCES documents (id),
    number INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    content TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (document_id, number)
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    document_id TEXT NOT NULL,
    revision_before INTEGER,
    revision_after INTEGER,
    content_hash TEXT,
    request_id TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    document_id TEXT NOT NULL,
    revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS trello_actions (
    action_id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ticket_test_runs (
    action_id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL,
    state TEXT NOT NULL,
    repo TEXT,
    head_sha TEXT,
    head_ref TEXT,
    run_id INTEGER,
    run_url TEXT,
    comment TEXT,
    error_type TEXT,
    dispatched_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trello_review_jobs (
    action_id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL,
    member TEXT NOT NULL,
    state TEXT NOT NULL,
    ticket TEXT,
    review_id TEXT,
    comment TEXT,
    outcome TEXT,
    error_type TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trello_test_case_jobs (
    action_id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL,
    ticket_id TEXT,
    member TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'pending', 'processing', 'ready_comment', 'commenting', 'ready_update',
        'updating', 'completed', 'failed', 'uncertain'
    )),
    comment TEXT,
    questions_json TEXT NOT NULL DEFAULT '[]',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    generation_outcome TEXT NOT NULL DEFAULT 'generated',
    error_type TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manual_test_cases (
    case_id TEXT PRIMARY KEY,
    source_action_id TEXT NOT NULL REFERENCES trello_test_case_jobs (action_id),
    source_card_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'approved', 'linked', 'rejected')),
    payload_json TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    content_hash TEXT NOT NULL,
    duplicate_of TEXT REFERENCES manual_test_cases (case_id),
    index_state TEXT NOT NULL CHECK (index_state IN ('not_indexed', 'pending', 'indexing', 'indexed', 'failed')),
    index_error_type TEXT,
    approved_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    rejected_by TEXT
);
CREATE INDEX IF NOT EXISTS manual_test_cases_status ON manual_test_cases (status, created_at);
CREATE TABLE IF NOT EXISTS manual_test_case_id_sequence (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_value INTEGER NOT NULL CHECK (next_value > 0)
);
CREATE TABLE IF NOT EXISTS manual_test_case_links (
    case_id TEXT NOT NULL REFERENCES manual_test_cases (case_id),
    ticket_id TEXT NOT NULL,
    card_id TEXT NOT NULL,
    linked_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (case_id, card_id)
);
CREATE TABLE IF NOT EXISTS manual_test_case_label_requests (
    card_id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manual_test_case_revisions (
    case_id TEXT NOT NULL REFERENCES manual_test_cases (case_id),
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (case_id, revision)
);
CREATE TABLE IF NOT EXISTS manual_test_case_duplicate_reviews (
    case_id TEXT PRIMARY KEY REFERENCES manual_test_cases (case_id),
    revision INTEGER NOT NULL,
    pool_version TEXT NOT NULL,
    actor TEXT NOT NULL,
    matches_json TEXT NOT NULL,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manual_test_case_index_jobs (
    case_id TEXT PRIMARY KEY REFERENCES manual_test_cases (case_id),
    state TEXT NOT NULL CHECK (state IN ('pending', 'indexing', 'indexed', 'failed')),
    error_type TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trello_done_sync (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    requested INTEGER NOT NULL,
    completed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS trello_done_format_warnings (
    card_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (card_id, content_hash)
);
CREATE TABLE IF NOT EXISTS trello_done_format_labels (
    card_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('pending', 'owned', 'uncertain')),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trello_done_label_ownership (
    card_id TEXT NOT NULL,
    label_name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'owned', 'uncertain')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (card_id, label_name)
);
CREATE TRIGGER IF NOT EXISTS revisions_no_update BEFORE UPDATE ON revisions
    BEGIN SELECT RAISE(ABORT, 'revisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS revisions_no_delete BEFORE DELETE ON revisions
    BEGIN SELECT RAISE(ABORT, 'revisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS manual_test_case_revisions_no_update
    BEFORE UPDATE ON manual_test_case_revisions
    BEGIN SELECT RAISE(ABORT, 'manual test case revisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS manual_test_case_revisions_no_delete
    BEFORE DELETE ON manual_test_case_revisions
    BEGIN SELECT RAISE(ABORT, 'manual test case revisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
    BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
    BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
"""


def _allow_rejected_cases(connection: sqlite3.Connection) -> None:
    """Rebuild a case table created before drafts could be rejected.

    SQLite cannot change a CHECK constraint in place. Other tables refer to this one by
    name, and this connection does not enforce foreign keys while it is replaced.
    """
    created = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='manual_test_cases'"
    ).fetchone()[0]
    if "'rejected'" in created:
        return
    start = SCHEMA.index("CREATE TABLE IF NOT EXISTS manual_test_cases (")
    table = SCHEMA[start:SCHEMA.index("\n);", start) + 3]
    columns = ", ".join(
        row[1] for row in connection.execute("PRAGMA table_info(manual_test_cases)")
    )
    connection.execute(table.replace(
        "IF NOT EXISTS manual_test_cases (", "manual_test_cases_new (", 1
    ).rstrip(";"))
    connection.execute(
        f"INSERT INTO manual_test_cases_new ({columns}) SELECT {columns} FROM manual_test_cases"
    )
    connection.execute("DROP TABLE manual_test_cases")
    connection.execute("ALTER TABLE manual_test_cases_new RENAME TO manual_test_cases")
    connection.execute(
        "CREATE INDEX manual_test_cases_status ON manual_test_cases (status, created_at)"
    )


class Database:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._path)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(trello_test_case_jobs)")
            }
            if "ticket_id" not in columns:
                connection.execute("ALTER TABLE trello_test_case_jobs ADD COLUMN ticket_id TEXT")
            if "generation_outcome" not in columns:
                connection.execute(
                    "ALTER TABLE trello_test_case_jobs "
                    "ADD COLUMN generation_outcome TEXT NOT NULL DEFAULT 'generated'"
                )
            if "warnings_json" not in columns:
                connection.execute(
                    "ALTER TABLE trello_test_case_jobs "
                    "ADD COLUMN warnings_json TEXT NOT NULL DEFAULT '[]'"
                )
            links = {
                row[1]
                for row in connection.execute("PRAGMA table_info(manual_test_case_links)")
            }
            if "covers_json" not in links:
                connection.execute(
                    "ALTER TABLE manual_test_case_links "
                    "ADD COLUMN covers_json TEXT NOT NULL DEFAULT '[]'"
                )
            connection.execute(
                "UPDATE trello_test_case_jobs SET ticket_id=( "
                "SELECT MAX(ticket_id) FROM manual_test_cases "
                "WHERE source_action_id=trello_test_case_jobs.action_id) "
                "WHERE ticket_id IS NULL"
            )
            _allow_rejected_cases(connection)
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    @contextmanager
    def transaction(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        """Open one connection per operation; writers take the lock up front."""
        connection = sqlite3.connect(self._path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
