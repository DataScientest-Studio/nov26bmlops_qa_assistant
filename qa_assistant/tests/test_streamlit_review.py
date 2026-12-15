from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
from streamlit.testing.v1 import AppTest

APP_PATH = str(Path(__file__).resolve().parents[1] / "frontend" / "app.py")
# The first table render imports pandas and pyarrow, which can exceed the 3 s default.
TIMEOUT = 30


class Response:
    def __init__(self, data, status=200):
        self.data = data
        self.status_code = status
        self.ok = status < 400

    def json(self):
        return self.data


REVIEW = {
    "ticket_id": "TX-109",
    "status": "awaiting_clarification",
    "report": {
        "mode": "simulated",
        "title": "Fast enough API",
        "summary": "1 of 1 criteria need a clarification.",
        "criteria": [
            {
                "criterion_id": "AC-109-1",
                "status": "uncertain",
                "text": "The API responds fast enough.",
                "question": "What response time is required?",
                "rationale": "No expected result.",
                "next_action": "Answer.",
            }
        ],
        "citations": [],
        "scope": {"test_files": []},
        "notes": [],
    },
}

SUMMARY = {
    "since": "2026-01-01T00:00:00+00:00",
    "requests": {"total": 3, "routes": []},
    "llm": {
        "calls": 1,
        "errors": 0,
        "input_tokens": 10,
        "output_tokens": 5,
        "average_ms": 12.0,
        "cost_usd": None,
        "unpriced_calls": 1,
    },
    "reviews": {},
}


@pytest.fixture
def api(monkeypatch):
    def post(url, json, headers, timeout):
        if url.endswith("/login"):
            return Response({"session_id": "alice", "access_token": "token"})
        return Response(REVIEW, 201)

    def get(url, headers, timeout):
        assert headers == {"Authorization": "Bearer token"}
        if url.endswith("/tickets"):
            return Response([{"id": "TX-109", "title": "Fast", "status": "ready_for_test"}])
        return Response(SUMMARY)

    mocks = Mock(post=Mock(side_effect=post), get=Mock(side_effect=get))
    monkeypatch.setattr(requests, "post", mocks.post)
    monkeypatch.setattr(requests, "get", mocks.get)
    return mocks


def open_page(page):
    app = AppTest.from_file(APP_PATH, default_timeout=TIMEOUT).run()
    app.text_input[0].set_value("alice")
    app.text_input[1].set_value("secure-password")
    next(item for item in app.button if item.label == "Sign in").click().run()
    app.radio[0].set_value(page).run()
    assert not app.exception
    return app


def test_review_page_shows_the_question_of_an_ambiguous_ticket(api):
    app = open_page("Ticket review")
    app.text_input[0].set_value("tx-109")
    next(item for item in app.button if item.label == "Request review").click().run()

    assert not app.exception
    assert api.post.call_args.kwargs["json"] == {"ticket_id": "TX-109"}
    assert app.warning[0].value == "What response time is required?"


def test_review_page_shows_model_evidence(api):
    review = deepcopy(REVIEW)
    review["report"]["mode"] = "llm"
    review["report"]["ticket_assessment"] = {
        "summary": "Clarification needed.",
        "findings": [{
            "category": "contradiction", "criterion_id": "AC-109-1",
            "explanation": "The limit differs.", "question": "Which limit applies?",
            "spec_evidence": [{
                "source": "docs/FUNCTIONAL_SPEC.md", "section": "5.1",
                "version": "1", "line": 12, "content_hash": "abc",
                "excerpt": "The limit is 5.",
            }],
        }],
    }
    api.post.side_effect = lambda url, json, headers, timeout: (
        Response({"session_id": "alice", "access_token": "token"})
        if url.endswith("/login") else Response(review, 201)
    )
    app = open_page("Ticket review")
    next(item for item in app.button if item.label == "Request review").click().run()
    assert not app.exception
    assert any("5.1" in item.label for item in app.expander)
    assert any(item.value == "The limit is 5." for item in app.code)
    assert any(item.value == "Which limit applies?" for item in app.warning)


def test_blocked_review_does_not_claim_ticket_was_not_found(api):
    review = deepcopy(REVIEW)
    review["status"] = "blocked"
    review["report"] = {"summary": "Model assessment failed; see the service log."}
    api.post.side_effect = lambda url, json, headers, timeout: (
        Response({"session_id": "alice", "access_token": "token"})
        if url.endswith("/login") else Response(review, 201)
    )
    app = open_page("Ticket review")
    next(item for item in app.button if item.label == "Request review").click().run()
    assert not app.exception
    assert any(item.value == "TX-109" for item in app.subheader)
    assert not any("no ticket found" in item.value for item in app.subheader)
    assert app.error[0].value == "Model assessment failed; see the service log."


def test_monitoring_page_does_not_invent_a_cost(api):
    app = open_page("Monitoring")

    assert {item.label: item.value for item in app.metric}["Estimated cost"] == "unknown"


def test_monitoring_page_shows_retrieval_metrics(api):
    summary = deepcopy(SUMMARY)
    summary["rag"] = {
        "searches": 3, "empty": 1, "errors": 1, "returned_passages": 2,
        "average_ms": 12.5,
        "by_kind": [
            {"kind": "spec", "searches": 2, "empty": 1, "errors": 0,
             "returned_passages": 2, "average_ms": 10.0},
            {"kind": "test", "searches": 1, "empty": 0, "errors": 1,
             "returned_passages": 0, "average_ms": 17.5},
        ],
    }
    api.get.side_effect = lambda url, headers, timeout: Response(summary)
    app = open_page("Monitoring")

    metrics = {item.label: item.value for item in app.metric}
    assert metrics["Searches"] == "3"
    assert metrics["Empty searches"] == "1"
    assert metrics["Search errors"] == "1"
    assert metrics["Average search latency"] == "12.5 ms"
    assert any("before workflow filtering" in item.value for item in app.caption)


def test_expired_token_returns_to_sign_in(api):
    api.get.side_effect = lambda url, headers, timeout: Response({"detail": "x"}, 401)
    app = AppTest.from_file(APP_PATH, default_timeout=TIMEOUT).run()
    app.text_input[0].set_value("alice")
    app.text_input[1].set_value("secure-password")
    next(item for item in app.button if item.label == "Sign in").click().run()
    app.radio[0].set_value("Monitoring").run()

    assert "token" not in app.session_state
