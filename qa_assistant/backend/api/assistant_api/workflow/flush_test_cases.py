"""Safely clear manual test cases from SQLite and the Meilisearch index."""

import fcntl

from backend.api.assistant_api.core.clients import create_meili_client
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.rag.index import MeilisearchIndex
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.manual_test_cases import ManualTestCaseStore


def main() -> int:
    settings = Settings.from_env()
    if not settings.database_path.is_file():
        raise FileNotFoundError(
            "Workflow database does not exist; start the assistant before flushing test cases."
        )

    index = MeilisearchIndex(create_meili_client(), settings.meili_index)
    print(
        "This permanently removes manual test cases, their generation history, "
        "links, revisions, and manual-case index documents. "
        "Source-code test documents and other RAG data are kept."
    )
    try:
        confirmation = input("Type 'flush' to continue: ").strip()
    except EOFError:
        confirmation = ""
    if confirmation != "flush":
        print("Cancelled; no test-case data was removed.")
        return 0

    lock_path = settings.database_path.with_name(
        settings.database_path.name + ".trello-test-cases.lock"
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                "The Trello test-case worker is active; retry after it finishes."
            ) from exc
        store = ManualTestCaseStore(Database(settings.database_path))
        deleted_documents = index.delete_manual_test_cases()
        deleted_rows = store.flush()

    print(f"Removed {deleted_documents} manual test-case documents from Meilisearch.")
    print("Removed SQLite rows: " + ", ".join(
        f"{name}={count}" for name, count in deleted_rows.items()
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
