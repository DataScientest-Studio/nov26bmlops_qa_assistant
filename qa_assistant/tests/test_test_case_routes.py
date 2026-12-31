from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.adapters.trello.models import BoardEvent
from backend.api.assistant_api.core.schemas import ManualTestCase
from backend.api.assistant_api.routes import test_cases as route
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.manual_test_cases import ManualTestCaseStore


def manual_case(title):
    return ManualTestCase(
        title=title,
        level="integration",
        criterion_id="AC-107-2",
        criterion="Ingesting the same source twice does not duplicate data.",
        preconditions=["A temporary SQLite database is configured."],
        steps=["Ingest the source twice."],
        expected="Only one copy of the rows is stored.",
        basis="Ticket acceptance criterion AC-107-2.",
    )


def add_draft(store, action_id, card_id, ticket_id, title):
    store.enqueue(BoardEvent(action_id, "card_moved", card_id, "qa"))
    store.update_job(action_id, "processing")
    store.save_generation(action_id, ticket_id, [manual_case(title)], [])
    return store.list_cases("draft")[0]


class FakePipeline:
    def __init__(self, store):
        self.store = store

    def find_duplicates(self, case):
        version, approved = self.store.approved_snapshot()
        return version, [
            {"case_id": approved[0]["case_id"], "reason": "Same behavior."}
        ]


def setup_api(tmp_path):
    store = ManualTestCaseStore(Database(tmp_path / "workflow.sqlite3"))
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[route.get_current_user] = lambda: "qa"
    app.dependency_overrides[route.get_approvers] = lambda: {"qa"}
    app.dependency_overrides[route.get_case_store] = lambda: store
    app.dependency_overrides[route.get_pipeline] = lambda: FakePipeline(store)
    return TestClient(app), store


def test_duplicate_review_returns_candidates_and_allows_linking(tmp_path):
    client, store = setup_api(tmp_path)
    first = add_draft(store, "action-1", "card-1", "TX-107", "Existing case")
    pool_version, _ = store.approved_snapshot()
    store.record_duplicate_review(first["case_id"], "qa", first["revision"], pool_version, [])
    approved = store.approve(first["case_id"], "qa", first["revision"], pool_version)
    second = add_draft(store, "action-2", "card-2", "TX-108", "Potential duplicate")

    response = client.post(
        f"/test-cases/{second['case_id']}/duplicates",
        json={"revision": second["revision"]},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["matches"][0]["case_id"] == approved["case_id"]
    assert data["matches"][0]["reason"] == "Same behavior."
    linked = client.post(
        f"/test-cases/{second['case_id']}/link-duplicate",
        json={
            "revision": second["revision"],
            "reviewed_pool_version": data["pool_version"],
            "target_case_id": approved["case_id"],
        },
    )
    assert linked.status_code == 200
    assert linked.json()["status"] == "linked"
    linked_cases = client.get("/test-cases?status=linked")
    assert linked_cases.status_code == 200
    assert linked_cases.json()[0]["duplicate_case"]["case_id"] == approved["case_id"]


def test_generation_history_route_is_not_captured_as_a_case_id(tmp_path):
    client, store = setup_api(tmp_path)
    add_draft(store, "action-1", "card-1", "TX-107", "Case")

    response = client.get("/test-cases/generations")

    assert response.status_code == 200
    assert response.json()[0]["card_id"] == "card-1"
    assert response.json()[0]["ticket_id"] == "TX-107"
    assert response.json()[0]["created_at"]
    assert response.json()[0]["case_count"] == 1


def test_generation_history_returns_all_warnings(tmp_path):
    client, store = setup_api(tmp_path)
    event = BoardEvent("warnings", "card_moved", "card-1", "qa")
    store.enqueue(event)
    store.update_job(event.action_id, "processing")
    warnings = [f"Warning {i}" for i in range(12)]
    store.save_generation(event.action_id, "TX-107", [], [], warnings=warnings)

    response = client.get("/test-cases/generations")

    assert response.status_code == 200
    assert response.json()[0]["warnings"] == warnings


def test_approval_route_does_not_require_a_duplicate_check(tmp_path):
    client, store = setup_api(tmp_path)
    draft = add_draft(store, "action-1", "card-1", "TX-107", "New case")

    response = client.post(
        f"/test-cases/{draft['case_id']}/approve",
        json={"revision": draft["revision"]},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "approved"


def test_only_an_approver_may_approve_or_link_a_case(tmp_path):
    client, store = setup_api(tmp_path)
    client.app.dependency_overrides[route.get_approvers] = lambda: {"lead"}
    draft = add_draft(store, "action-1", "card-1", "TX-107", "New case")

    approved = client.post(
        f"/test-cases/{draft['case_id']}/approve", json={"revision": draft["revision"]}
    )
    linked = client.post(
        f"/test-cases/{draft['case_id']}/link-duplicate",
        json={"revision": draft["revision"], "reviewed_pool_version": "v",
              "target_case_id": "other"},
    )

    assert (approved.status_code, linked.status_code) == (403, 403)
    assert store.get_case(draft["case_id"])["status"] == "draft"


def test_reviewer_outcomes_of_proposed_cases_are_counted(tmp_path):
    client, store = setup_api(tmp_path)
    draft = add_draft(store, "action-1", "card-1", "TX-107", "Approved as written")
    add_draft(store, "action-2", "card-2", "TX-108", "Left as draft")
    client.post(f"/test-cases/{draft['case_id']}/approve", json={"revision": draft["revision"]})

    assert store.outcome_counts() == {
        "proposed": 2, "approved_unchanged": 1, "approved_edited": 0,
        "linked_duplicate": 0, "rejected": 0, "not_approved": 1,
    }


def test_only_an_approver_can_reject_a_draft(tmp_path):
    client, store = setup_api(tmp_path)
    draft = add_draft(store, "action-1", "card-1", "TX-107", "Unwanted case")
    url = f"/test-cases/{draft['case_id']}/reject"
    body = {"revision": draft["revision"]}

    client.app.dependency_overrides[route.get_approvers] = lambda: {"someone-else"}
    assert client.post(url, json=body).status_code == 403
    client.app.dependency_overrides[route.get_approvers] = lambda: {"qa"}

    assert client.post(url, json=body).json()["status"] == "rejected"
    assert client.post(url, json=body).status_code == 409
    assert client.post("/test-cases/TC-99/reject", json=body).status_code == 404
    assert client.get("/test-cases?status=rejected").json()[0]["rejected_by"] == "qa"
