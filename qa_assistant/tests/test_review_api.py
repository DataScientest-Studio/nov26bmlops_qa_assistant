import pytest
from fastapi.testclient import TestClient

from backend.api.assistant_api.routes.common import get_current_user
from backend.api.assistant_api.routes.workflow_dependencies import get_services
from backend.api.assistant_api.workflow.factory import build_services
from workflow_fixtures import make_settings


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    from backend.api.assistant_api.main import app

    services = build_services(make_settings(tmp_path))
    monkeypatch.setitem(app.dependency_overrides, get_services, lambda: services)

    def sign_in(user):
        monkeypatch.setitem(
            app.dependency_overrides, get_current_user, lambda: user
        )

    sign_in("alice")
    client = TestClient(app)
    client.sign_in = sign_in
    return client


DOCUMENT = {
    "title": "Answer",
    "doc_class": "clarification",
    "source": "clarifications/TX-2",
    "content": "Agreed target: to be decided.",
}


def test_review_is_created_once_per_key_and_can_be_read(api):
    headers = {"Idempotency-Key": "click-1"}
    first = api.post("/reviews", json={"ticket_id": "TX-1"}, headers=headers)
    again = api.post("/reviews", json={"ticket_id": "TX-1"}, headers=headers)
    other = api.post("/reviews", json={"ticket_id": "TX-2"}, headers=headers)

    assert (first.status_code, again.status_code, other.status_code) == (201, 200, 409)
    assert again.json()["id"] == first.json()["id"]
    assert first.json()["status"] == "awaiting_assessment"
    assert api.get(f"/reviews/{first.json()['id']}").json() == first.json()
    assert [item["id"] for item in api.get("/reviews").json()] == [first.json()["id"]]
    assert api.get("/reviews/unknown").status_code == 404
    assert [item["id"] for item in api.get("/tickets").json()] == ["TX-1", "TX-2"]


@pytest.mark.parametrize(
    "body", [{}, {"ticket_id": "../etc"}, {"ticket_id": "TX-1", "issue_number": 0}]
)
def test_invalid_review_requests_are_rejected(api, body):
    assert api.post("/reviews", json=body).status_code == 422


def test_only_maintainers_change_documents(api):
    api.sign_in("mallory")
    assert api.post("/documents", json=DOCUMENT).status_code == 403
    assert api.delete("/documents/any").status_code == 403

    api.sign_in("alice")
    created = api.post("/documents", json=DOCUMENT)
    assert created.status_code == 201
    document_id = created.json()["document"]["id"]
    assert api.post("/documents", json=DOCUMENT).status_code == 200
    edited = api.put(f"/documents/{document_id}", json={"content": "Second version."})
    assert (edited.status_code, edited.json()["revision"]) == (201, 2)
    assert api.delete(f"/documents/{document_id}").status_code == 204

    api.sign_in("mallory")
    assert len(api.get(f"/documents/{document_id}/revisions").json()) == 2
    assert [event["action"] for event in api.get("/audit").json()] == [
        "add",
        "edit",
        "delete",
    ]


def test_held_out_document_is_refused(api):
    body = {**DOCUMENT, "source": "data/evaluation_sets/reference_cases.csv"}

    assert api.post("/documents", json=body).status_code == 422
    assert api.put("/documents/missing", json={"content": "x"}).status_code == 404


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/tickets"),
        ("get", "/reviews"),
        ("get", "/documents"),
        ("get", "/audit"),
        ("get", "/monitoring/summary"),
        ("delete", "/documents/any"),
    ],
)
def test_routes_require_a_token(monkeypatch, method, path):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    from backend.api.assistant_api.main import app

    assert getattr(TestClient(app), method)(path).status_code == 401


def test_requests_are_measured_by_route_template(api):
    review_id = api.post("/reviews", json={"ticket_id": "TX-1"}).json()["id"]
    api.get(f"/reviews/{review_id}")
    api.get("/no-such-page")

    text = api.get("/metrics").text
    routes = {
        item["route"] for item in api.get("/monitoring/summary").json()["requests"]["routes"]
    }

    assert 'route="/reviews/{review_id}"' in text
    assert review_id not in text
    assert "no-such-page" not in text
    assert {"/reviews", "/reviews/{review_id}", "unmatched"} <= routes
    assert 'route="/metrics"' not in text
