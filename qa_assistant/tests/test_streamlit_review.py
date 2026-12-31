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
    "id": "review-1",
    "ticket_id": "TX-109",
    "status": "awaiting_clarification",
    "created_at": "2026-01-01",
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

CASE = {
    "case_id": "tc-123",
    "ticket_id": "TX-107",
    "status": "draft",
    "revision": 1,
    "created_at": "2026-01-01",
    "index_state": "not_indexed",
    "index_error_type": None,
    "case": {
        "title": "Same source is ingested once",
        "level": "integration",
        "criterion_id": "AC-107-2",
        "criterion": "Repeated ingestion does not duplicate data.",
        "preconditions": ["A temporary database is configured."],
        "steps": ["Ingest the same source twice."],
        "expected": "Only one copy of each row is stored.",
        "basis": "TX-107 acceptance criterion AC-107-2.",
    },
    "questions": [],
}


@pytest.fixture
def api(monkeypatch):
    def post(url, json, headers, timeout):
        if url.endswith("/login"):
            return Response({"session_id": "alice", "access_token": "token"})
        if url.endswith("/tc-123/duplicates"):
            return Response({
                "case_id": "tc-123",
                "revision": 1,
                "pool_version": "pool-v1",
                "matches": [],
            })
        if url.endswith("/tc-123/approve"):
            return Response({**CASE, "status": "approved"})
        return Response(REVIEW, 201)

    def get(url, headers, timeout):
        assert headers == {"Authorization": "Bearer token"}
        if url.endswith("/tickets"):
            return Response([{"id": "TX-109", "title": "Fast", "status": "ready_for_test"}])
        if url.endswith("/reviews"):
            return Response([])
        if url.endswith("/feedback"):
            return Response([])
        if url.endswith("/test-cases?status=approved"):
            return Response([])
        if url.endswith("/test-cases?status=draft"):
            return Response([CASE])
        if url.endswith("/test-cases?status=linked"):
            return Response([])
        if url.endswith("/test-cases/generations"):
            return Response([])
        return Response(SUMMARY)

    mocks = Mock(
        post=Mock(side_effect=post),
        get=Mock(side_effect=get),
        patch=Mock(return_value=Response(CASE)),
    )
    monkeypatch.setattr(requests, "post", mocks.post)
    monkeypatch.setattr(requests, "get", mocks.get)
    monkeypatch.setattr(requests, "patch", mocks.patch)
    return mocks


def open_page(page):
    app = AppTest.from_file(APP_PATH, default_timeout=TIMEOUT).run()
    app.text_input[0].set_value("alice")
    app.text_input[1].set_value("secure-password")
    next(item for item in app.button if item.label == "Sign in").click().run()
    app.radio[0].set_value(page).run()
    assert not app.exception
    return app


@pytest.mark.parametrize(("value", "expected"), [
    (None, ["Ticket review", "Test case review", "Monitoring", "History", "Chat"]),
    ("false", ["Ticket review", "Test case review", "Monitoring", "History", "Chat"]),
    ("TRUE", [
        "Ticket review", "Test case review", "Code analysis", "Test generation", "Test explanation",
        "Complete pipeline", "Monitoring", "History", "Chat",
    ]),
])
def test_feature_menu_respects_legacy_flag(api, monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("DISPLAY_LEGACY_POC_FEATURES", raising=False)
    else:
        monkeypatch.setenv("DISPLAY_LEGACY_POC_FEATURES", value)
    app = open_page("Ticket review")
    assert app.radio[0].options == expected
    assert app.radio[0].value == "Ticket review"


def test_invalid_legacy_flag_is_reported(api, monkeypatch):
    monkeypatch.setenv("DISPLAY_LEGACY_POC_FEATURES", "invalid")
    app = AppTest.from_file(APP_PATH, default_timeout=TIMEOUT).run()
    app.text_input[0].set_value("alice")
    app.text_input[1].set_value("secure-password")
    next(item for item in app.button if item.label == "Sign in").click().run()
    assert app.error[0].value == "DISPLAY_LEGACY_POC_FEATURES must be true or false."


def test_manual_case_review_keeps_edit_and_new_case_actions_without_similarity_flow(api):
    app = open_page("Test case review")
    app.selectbox[0].select("tc-123").run()
    assert any(item.label == "Save edits" for item in app.button)
    assert any(item.label == "Save as a new case" for item in app.button)
    assert not any(
        "similar" in item.label.lower() or "link" in item.label.lower()
        for item in app.button
    )

    next(item for item in app.button if item.label == "Save edits").click().run()
    assert not app.exception
    assert api.patch.call_args.args[0].endswith("/test-cases/tc-123")

    next(item for item in app.button if item.label == "Save as a new case").click().run()
    assert not app.exception
    assert api.post.call_args.kwargs["json"] == {"revision": 1}


def test_manual_case_can_be_saved_as_new_without_other_review_actions(api):
    app = open_page("Test case review")
    app.selectbox[0].select("tc-123").run()

    next(item for item in app.button if item.label == "Save as a new case").click().run()

    assert not app.exception
    assert api.post.call_args.kwargs["json"] == {"revision": 1}
    assert api.post.call_args.args[0].endswith("/tc-123/approve")


def test_manual_case_draft_can_be_rejected(api):
    app = open_page("Test case review")
    app.selectbox[0].select("tc-123").run()

    next(item for item in app.button if item.label == "Reject draft").click().run()

    assert not app.exception
    assert api.post.call_args.args[0].endswith("/tc-123/reject")
    assert api.post.call_args.kwargs["json"] == {"revision": 1}


def test_approval_waits_for_explicit_selection_before_loading_next_draft(api):
    second_case = deepcopy(CASE)
    second_case.update(case_id="tc-456", ticket_id="TX-108")
    second_case["case"] = {**CASE["case"], "title": "Second draft"}
    approved = False
    original_post = api.post.side_effect
    original_get = api.get.side_effect

    def post(url, json, headers, timeout):
        nonlocal approved
        response = original_post(url, json, headers, timeout)
        if url.endswith("/tc-123/approve"):
            approved = True
        return response

    def get(url, headers, timeout):
        if url.endswith("/test-cases?status=draft"):
            return Response([second_case] if approved else [CASE, second_case])
        return original_get(url, headers, timeout)

    api.post.side_effect = post
    api.get.side_effect = get
    app = open_page("Test case review")
    app.selectbox[0].select("tc-123").run()

    next(item for item in app.button if item.label == "Save as a new case").click().run()

    assert not app.exception
    assert any("Case approved as a new case." in item.value for item in app.success)
    assert app.selectbox[0].value is None
    assert not any(item.label == "Save as a new case" for item in app.button)
    app.selectbox[0].select("tc-456").run()
    assert any(item.label == "Save as a new case" for item in app.button)


def test_recent_generations_show_ticket_id_and_readable_timestamp(api):
    api.get.side_effect = lambda url, headers, timeout: (
        Response([{
            "action_id": "action-1",
            "card_id": "card-1",
            "ticket_id": "TX-107",
            "state": "completed",
            "case_count": 0,
            "linked_count": 0,
            "generation_outcome": "already_covered",
            "comment": "Approved test cases already cover all acceptance criteria.",
            "created_at": "2026-01-01T12:30:00+00:00",
            "updated_at": "2026-01-01T12:30:00+00:00",
            "questions": [],
        }])
        if url.endswith("/test-cases/generations")
        else Response([])
        if url.endswith("/test-cases?status=approved")
        or url.endswith("/test-cases?status=linked")
        else Response([CASE])
        if url.endswith("/test-cases?status=draft")
        else Response(SUMMARY)
    )
    app = open_page("Test case review")

    assert any(
        "TX-107" in item.value and "01 Jan 2026, 12:30 UTC" in item.value
        for item in app.markdown
    )
    assert any("all criteria already covered; no new cases" in item.value for item in app.markdown)
    assert any("Approved test cases already cover" in item.value for item in app.caption)


def test_recent_generations_show_all_warnings(api):
    warnings = [f"Warning {i}" for i in range(12)]
    def get(url, headers, timeout):
        if url.endswith("/test-cases/generations"):
            return Response([{
                "action_id": "action-1",
                "card_id": "card-1",
                "ticket_id": "TX-107",
                "state": "completed",
                "case_count": 1,
                "generation_outcome": "generated_with_warnings",
                "comment": "Some warnings are on the card.",
                "warnings": warnings,
                "created_at": "2026-01-01T12:30:00+00:00",
                "questions": [],
            }])
        if "/test-cases?" in url:
            return Response([])
        return Response(SUMMARY)

    api.get.side_effect = get
    app = open_page("Test case review")

    assert not app.exception
    assert [item.value for item in app.text] == warnings


@pytest.mark.parametrize(
    ("outcome", "state", "summary", "comment"),
    [
        ("missing_specification", "completed", "no referenced specification available",
         "No referenced specification passages were available."),
        ("generation_error", "failed", "generation failed",
         "The model response had an invalid format."),
    ],
)
def test_recent_generations_explain_errors(api, outcome, state, summary, comment):
    def get(url, headers, timeout):
        if url.endswith("/test-cases/generations"):
            return Response([{
                "action_id": "action-1",
                "card_id": "card-1",
                "ticket_id": "TX-107",
                "state": state,
                "case_count": 0,
                "generation_outcome": outcome,
                "comment": comment,
                "created_at": "2026-01-01T12:30:00+00:00",
                "questions": [],
            }])
        if "/test-cases?" in url:
            return Response([])
        return Response(SUMMARY)

    api.get.side_effect = get
    app = open_page("Test case review")

    assert not app.exception
    assert any(summary in item.value for item in app.markdown)
    assert any(comment in item.value for item in app.caption)


def test_approved_cases_table_has_the_requested_columns(api):
    approved = {
        **CASE,
        "status": "approved",
        "index_state": "indexed",
        "linked_tickets": [{"ticket_id": "TX-108"}],
    }

    def get(url, headers, timeout):
        if url.endswith("/test-cases?status=approved"):
            return Response([approved])
        if url.endswith("/test-cases?status=draft"):
            return Response([])
        if url.endswith("/test-cases?status=linked"):
            return Response([])
        if url.endswith("/test-cases/generations"):
            return Response([])
        return Response(SUMMARY)

    api.get.side_effect = get
    app = open_page("Test case review")

    assert not app.exception
    assert list(app.dataframe[0].value.columns) == [
        "Case ID", "Title", "Linked tickets", "Status", "Index Error",
    ]
    assert app.dataframe[0].value.loc[0, "Linked tickets"] == "TX-107, TX-108"


def test_review_page_shows_the_question_of_an_ambiguous_ticket(api):
    app = open_page("Ticket review")
    app.text_input[0].set_value("tx-109")
    next(item for item in app.button if item.label == "Request review").click().run()

    assert not app.exception
    assert api.post.call_args.kwargs["json"] == {"ticket_id": "TX-109"}
    assert app.warning[0].value == "What response time is required?"


@pytest.mark.parametrize("mode", ["live", "llm"])
def test_review_page_shows_model_evidence(api, mode):
    review = deepcopy(REVIEW)
    review["report"]["mode"] = mode
    excerpt = "### Responses\n\n| Situation | Status |\n| --- | --- |\n| Invalid | `422` |"
    review["report"]["ticket_assessment"] = {
        "summary": "Clarification needed.",
        "findings": [{
            "category": "contradiction", "criterion_id": "AC-109-1",
            "explanation": "The limit differs.", "question": "Which limit applies?",
            "spec_indices": [0],
            "spec_evidence": [{
                "source": "docs/FUNCTIONAL_SPEC.md", "section": "5.1",
                "version": "1", "line": 12, "content_hash": "abc",
                "excerpt": "Stored snapshot; do not display.",
            }],
        }],
    }
    api.post.side_effect = lambda url, json, headers, timeout: (
        Response({"session_id": "alice", "access_token": "token"})
        if url.endswith("/login") else Response(review, 201)
    )
    original_get = api.get.side_effect
    api.get.side_effect = lambda url, headers, timeout: (
        Response([{"spec_index": 0, "passage": {
            **review["report"]["ticket_assessment"]["findings"][0]["spec_evidence"][0],
            "excerpt": excerpt,
        }}])
        if url.endswith("/evidence") else original_get(url, headers, timeout)
    )
    app = open_page("Ticket review")
    next(item for item in app.button if item.label == "Request review").click().run()
    assert not app.exception
    assert any("**Mode:** live" in item.value for item in app.markdown)
    assert any("5.1" in item.label for item in app.expander)
    assert any(item.value == excerpt for item in app.markdown)
    assert not any(item.value == "Stored snapshot; do not display." for item in app.markdown)
    assert any(item.value == "Which limit applies?" for item in app.warning)
    api.get.side_effect = lambda url, headers, timeout: (
        Response({"detail": "Specification index is unavailable."}, 503)
        if url.endswith("/evidence") else original_get(url, headers, timeout)
    )
    app.run()
    assert any("Specification index is unavailable" in item.value for item in app.error)
    assert not any(item.value == "Stored snapshot; do not display." for item in app.markdown)


def test_feedback_buttons_save_and_restore_model_evidence(api):
    review = deepcopy(REVIEW)
    review["report"]["citations"] = [{
        "section": "5.1", "revision": 1, "heading": "Limit",
        "reason": "Referenced", "text": "The limit is 5.",
    }]
    review["report"]["ticket_assessment"] = {
        "summary": "Check the limit.",
        "findings": [{
            "category": "missing", "explanation": "Missing limit.", "question": "Which?",
            "spec_indices": [0],
            "spec_evidence": [{
                "source": "spec.md", "section": "5.1", "version": "1",
                "line": 12, "content_hash": "abc", "excerpt": "The limit is 5.",
            }],
        }, {
            "category": "missing", "explanation": "Other limit.", "question": "Which?",
            "spec_indices": [1],
            "spec_evidence": [{
                "source": "spec.md", "section": "5.2", "version": "1",
                "line": 20, "content_hash": "abc", "excerpt": "Other evidence.",
            }],
        }],
    }
    votes = {}

    def post(url, json, headers, timeout):
        if url.endswith("/login"):
            return Response({"session_id": "alice", "access_token": "token"})
        if url.endswith("/feedback"):
            key = (json["target_type"], json["finding_index"], json["citation_index"])
            votes[key] = json["helpful"]
            return Response({"saved": True})
        return Response(review, 201)

    def get(url, headers, timeout):
        if url.endswith("/tickets"):
            return Response([])
        if url.endswith("/reviews"):
            return Response([review])
        if url.endswith("/reviews/review-1"):
            return Response(review)
        if url.endswith("/evidence"):
            finding_index = int(url.split("/")[-2])
            finding = review["report"]["ticket_assessment"]["findings"][finding_index]
            return Response([{"spec_index": finding["spec_indices"][0], "passage": finding["spec_evidence"][0]}])
        return Response([
            {
                "target_type": key[0], "finding_index": key[1], "citation_index": key[2],
                "helpful_count": int(value), "not_helpful_count": int(not value),
                "my_vote": value,
            }
            for key, value in votes.items()
        ])

    api.post.side_effect = post
    api.get.side_effect = get
    app = open_page("Ticket review")
    next(item for item in app.button if item.label == "Request review").click().run()
    assert not app.exception
    assert len([item for item in app.button if item.label == "Helpful"]) == 2
    assert not any(item.label.startswith("Specification 5.1 (revision") for item in app.expander)
    next(item for item in app.button if item.key == "feedback-review-1-evidence-1-0-True").click().run()
    assert votes[("evidence", 1, 0)] is True
    assert next(item for item in app.button if item.key == "feedback-review-1-evidence-1-0-True").disabled
    next(item for item in app.button if item.key == "feedback-review-1-evidence-1-0-False").click().run()
    next(item for item in app.button if item.key == "feedback-review-1-evidence-0-0-True").click().run()
    assert votes == {("evidence", 1, 0): False, ("evidence", 0, 0): True}
    assert not app.exception
    app = open_page("Ticket review")
    app.selectbox[0].set_value("review-1").run()
    next(item for item in app.button if item.label == "Load review").click().run()
    assert next(item for item in app.button if item.key == "feedback-review-1-evidence-1-0-False").disabled
    assert next(item for item in app.button if item.key == "feedback-review-1-evidence-0-0-True").disabled
    assert any(item.value == "Your feedback: Not helpful" for item in app.caption)
    assert any(item.value == "Your feedback: Helpful" for item in app.caption)
    assert not app.exception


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
    cards = [item for item in app.get("flex_container") if item.proto.flex_container.border]
    assert len(cards) == 4
    assert [item.label for item in cards[0].metric] == [
        "Requests", "Model calls", "Tokens (in / out)", "Estimated cost"
    ]
    assert [card.subheader[0].value for card in cards[1:]] == [
        "RAG retrieval", "Requests by route", "Reviews by status"
    ]


def test_monitoring_page_shows_retrieval_metrics(api):
    summary = deepcopy(SUMMARY)
    summary["rag"] = {
        "searches": 3, "empty": 1, "errors": 1, "fallbacks": 2,
        "returned_passages": 2,
        "average_ms": 12.5,
        "by_kind": [
            {"kind": "spec", "searches": 2, "empty": 1, "errors": 0, "fallbacks": 2,
             "returned_passages": 2, "average_ms": 10.0},
            {"kind": "test", "searches": 1, "empty": 0, "errors": 1, "fallbacks": 0,
             "returned_passages": 0, "average_ms": 17.5},
        ],
    }
    api.get.side_effect = lambda url, headers, timeout: Response(summary)
    app = open_page("Monitoring")

    metrics = {item.label: item.value for item in app.metric}
    assert metrics["Searches"] == "3"
    assert metrics["Empty searches"] == "1"
    assert metrics["Lexical fallbacks"] == "2"
    assert metrics["Search errors"] == "1"
    assert metrics["Average search latency"] == "12.5 ms"
    assert any("before workflow selection and validation" in item.value for item in app.caption)


def test_expired_token_returns_to_sign_in(api):
    app = AppTest.from_file(APP_PATH, default_timeout=TIMEOUT).run()
    app.text_input[0].set_value("alice")
    app.text_input[1].set_value("secure-password")
    next(item for item in app.button if item.label == "Sign in").click().run()
    api.get.side_effect = lambda url, headers, timeout: Response({"detail": "x"}, 401)
    app.radio[0].set_value("Monitoring").run()

    assert "token" not in app.session_state
