import json
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.adapters.trello.client import MemoryBoard
from backend.adapters.trello.models import Attachment, Card, TrelloError
from backend.adapters.trello.models import signature
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.routes import trello as route
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.trello import TrelloActionStore
from backend.api.assistant_api.workflow.trello_factory import TrelloRuntime

CALLBACK = "https://host.example/trello/webhook"
SECRET = "app-secret"
PULL_URL = "https://github.com/acme/taxi/pull/7"


class Recorder:
    def __init__(self):
        self.handled = []

    def relevant(self, event):
        return event.kind == "card_moved" and event.list_after == "Ready for test"

    def enqueue(self, event):
        self.handled.append(event)
        return "queued"


def body(before="In Progress", after="Ready for test"):
    return json.dumps({"action": {"id": "a1", "type": "updateCard", "data": {
        "card": {"id": "c1"}, "listBefore": {"name": before}, "listAfter": {"name": after}}}}).encode()


@pytest.fixture
def received(monkeypatch):
    monkeypatch.setenv("TRELLO_ENABLED", "false")
    monkeypatch.setenv("RAG_ENABLED", "false")
    monkeypatch.setenv("LLM_REVIEW_ENABLED", "false")
    monkeypatch.setenv("TRELLO_REVIEW_ENABLED", "false")
    monkeypatch.setenv("TRELLO_REVIEW_COMMENT_ENABLED", "false")
    recorder = Recorder()
    app = FastAPI()
    app.include_router(route.router)
    board = MemoryBoard()
    board.add_card(Card(
        "c1", "TX-101: Example", "", "Ready for test",
        ("TC_Gen_Completed", "Refinement_Completed"),
        (Attachment("PR", PULL_URL),),
    ))
    runtime = TrelloRuntime(recorder, SECRET, CALLBACK, board=board)
    app.dependency_overrides[route.get_trello] = lambda: runtime
    return TestClient(app), recorder, app


def post(client, payload, secret=SECRET, callback=CALLBACK, header="x-trello-webhook"):
    return client.post("/trello/webhook", content=payload,
                       headers={header: signature(payload, callback, secret),
                                "content-type": "application/json"})


def test_an_eligible_ready_for_test_event_is_accepted_and_handled(received):
    client, recorder, _ = received

    response = post(client, body())

    assert response.status_code == 200 and response.json() == {"status": "accepted"}
    assert [event.card_id for event in recorder.handled] == ["c1"]


def test_draft_to_to_do_is_queued_without_legacy_review(received, monkeypatch, caplog):
    import logging
    from unittest.mock import Mock

    client, recorder, _ = received
    _runtime_for(received).board.update_labels("c1", remove=("Refinement_Completed",))
    queue = Mock()
    queue.enqueue.return_value = "queued"
    monkeypatch.setenv("TRELLO_REVIEW_ENABLED", "true")
    monkeypatch.setattr(route, "get_trello_review_queue", lambda: queue)
    payload = json.dumps({"action": {"id": "a2", "type": "updateCard", "data": {
        "card": {"id": "c1"}, "listBefore": {"name": "Draft"},
        "listAfter": {"name": "To Do"}}}}).encode()
    with caplog.at_level(logging.INFO, logger="qa_assistant.trello_webhook"):
        assert post(client, payload).json() == {"status": "accepted"}
    assert queue.enqueue.call_args.args[0].card_id == "c1"
    assert recorder.handled == []
    assert "Trello card list changed action_id=a2 card_id=c1" in caplog.text
    assert "Trello review queued action_id=a2 card_id=c1 queue_state=queued" in caplog.text


def test_draft_to_to_do_is_ignored_when_card_is_refined(received, monkeypatch):
    from unittest.mock import Mock

    client, recorder, app = received
    queue = Mock()
    monkeypatch.setenv("TRELLO_REVIEW_ENABLED", "true")
    monkeypatch.setattr(route, "get_trello_review_queue", lambda: queue)
    runtime = app.dependency_overrides[route.get_trello]()
    runtime.board.update_labels("c1", add=("Refinement_Completed",))
    payload = json.dumps({"action": {"id": "a7", "type": "updateCard", "data": {
        "card": {"id": "c1"}, "listBefore": {"name": "Draft"},
        "listAfter": {"name": "To Do"}}}}).encode()

    assert post(client, payload).json() == {"status": "ignored"}
    queue.enqueue.assert_not_called()
    assert recorder.handled == []


def test_to_do_to_in_progress_queues_manual_case_generation(received):
    from unittest.mock import Mock

    client, recorder, app = received
    pipeline = Mock()
    pipeline.enqueue.return_value = "queued"
    runtime = TrelloRuntime(
        recorder, SECRET, CALLBACK, test_cases=pipeline, in_progress="In Progress"
    )
    app.dependency_overrides[route.get_trello] = lambda: runtime
    payload = json.dumps({"action": {"id": "a3", "type": "updateCard", "data": {
        "card": {"id": "c1"}, "listBefore": {"name": "To Do"},
        "listAfter": {"name": "In Progress"}}}}).encode()

    assert post(client, payload).json() == {"status": "accepted"}
    assert pipeline.enqueue.call_args.args[0].action_id == "a3"
    assert recorder.handled == []


def _runtime_for(received):
    return received[2].dependency_overrides[route.get_trello]()


def test_a_move_is_queued_even_when_the_card_cannot_be_read_yet(received, monkeypatch):
    client, recorder, _ = received

    def fail_read(_):
        raise TrelloError("Trello unavailable")

    monkeypatch.setattr(_runtime_for(received).board, "card", fail_read)

    assert post(client, body()).json() == {"status": "accepted"}
    assert [event.card_id for event in recorder.handled] == ["c1"]


def test_refinement_label_alone_does_not_trigger_test_generation(received):
    client, recorder, _ = received
    payload = json.dumps({"action": {"id": "a5", "type": "addLabelToCard", "data": {
        "card": {"id": "c1"}, "label": {"name": "Refinement_Completed"}}}}).encode()

    assert post(client, payload).json() == {"status": "ignored"}
    assert recorder.handled == []


def test_an_irrelevant_event_is_acknowledged_and_not_handled(received):
    client, recorder, _ = received

    assert post(client, body(after="Done")).json() == {"status": "ignored"}
    assert recorder.handled == []


@pytest.mark.parametrize("secret,callback", [("wrong", CALLBACK), (SECRET, CALLBACK + "x")])
def test_a_request_with_a_bad_signature_is_refused(received, secret, callback):
    client, recorder, _ = received

    assert post(client, body(), secret=secret, callback=callback).status_code == 401
    assert recorder.handled == []


def test_a_request_without_a_signature_is_refused(received):
    client, recorder, _ = received

    assert client.post("/trello/webhook", content=body()).status_code == 401
    assert recorder.handled == []


def test_a_signed_body_that_is_not_json_is_a_bad_request(received):
    client, _, _ = received

    assert post(client, b"not json").status_code == 400


def test_head_answers_200_so_trello_can_create_the_webhook(received):
    client, _, _ = received

    assert client.head("/trello/webhook").status_code == 200


def test_everything_is_unavailable_while_the_trigger_is_disabled(received):
    client, _, app = received
    app.dependency_overrides[route.get_trello] = lambda: None

    assert client.head("/trello/webhook").status_code == 503
    assert post(client, body()).status_code == 503


def trello_settings(**overrides):
    values = dict(
        trello_enabled=True, trello_api_key="k", trello_api_secret="s", trello_token="t",
        trello_board_id="b", trello_callback_url=CALLBACK, github_token="g",
        rag_enabled=True, meili_url="http://m:7700", meili_key="mk",
        rag_hybrid_enabled=True, tei_url="http://tei:80",
        llm_review_enabled=True, proxy_url="http://p:4000", proxy_key="pk")
    return Settings(**{**values, **overrides})


def test_trello_list_defaults_and_explicit_override(monkeypatch):
    monkeypatch.setenv("TRELLO_ENABLED", "false")
    monkeypatch.setenv("RAG_ENABLED", "false")
    monkeypatch.setenv("LLM_REVIEW_ENABLED", "false")
    monkeypatch.setenv("TRELLO_REVIEW_ENABLED", "false")
    monkeypatch.setenv("TRELLO_REVIEW_COMMENT_ENABLED", "false")
    monkeypatch.delenv("TRELLO_LIST_IN_PROGRESS", raising=False)
    monkeypatch.delenv("TRELLO_LIST_READY_FOR_TEST", raising=False)
    settings = Settings.from_env()
    assert (settings.trello_list_in_progress, settings.trello_list_ready_for_test) == (
        "In Progress", "Ready for test",
    )
    monkeypatch.setenv("TRELLO_LIST_IN_PROGRESS", "Custom progress")
    assert Settings.from_env().trello_list_in_progress == "Custom progress"


def test_the_trigger_needs_every_credential_before_it_can_be_enabled():
    assert trello_settings().trello_enabled

    for missing in ("trello_api_secret", "trello_token", "trello_board_id"):
        with pytest.raises(ValidationError, match="TRELLO_ENABLED requires"):
            trello_settings(**{missing: None})


def test_the_github_token_is_optional():
    assert trello_settings(github_token=None).github_token is None


def test_the_callback_url_must_be_https_and_is_kept_exactly():
    with pytest.raises(ValidationError, match="https"):
        trello_settings(trello_callback_url="http://host.example/trello/webhook")

    assert trello_settings(trello_callback_url=CALLBACK + "/").trello_callback_url == CALLBACK + "/"


def test_the_trigger_needs_model_review_to_be_configured():
    with pytest.raises(ValidationError, match="LLM_REVIEW_ENABLED"):
        trello_settings(llm_review_enabled=False)


def test_the_trigger_is_off_by_default():
    assert Settings().trello_enabled is False


def test_an_action_is_recorded_once_and_its_outcome_is_kept(tmp_path):
    store = TrelloActionStore(Database(tmp_path / "db.sqlite3"))
    now = datetime(2026, 12, 23, tzinfo=UTC)

    assert store.enqueue("a1", "c1", "card_moved", now) is True
    assert store.enqueue("a1", "c1", "card_moved", now) is False
    assert store.unfinished() == [("a1", "c1")]
    store.finish("a1", "failed", "x" * 900)

    assert store.status("a1") == "failed" and store.status("zzz") is None
    assert store.unfinished() == []


@pytest.mark.parametrize("labels_removed", [(), ("Refinement_Completed",)])
def test_a_move_to_ready_for_test_queues_the_test_run_without_any_label(received, labels_removed):
    from unittest.mock import Mock

    client, recorder, app = received
    runtime = app.dependency_overrides[route.get_trello]()
    runtime.board.update_labels("c1", remove=labels_removed)
    test_runs = Mock()
    test_runs.relevant.return_value = True
    test_runs.enqueue.return_value = "queued"
    app.dependency_overrides[route.get_trello] = lambda: TrelloRuntime(
        recorder, SECRET, CALLBACK, board=runtime.board, test_runs=test_runs)

    response = post(client, body())

    assert response.json() == {"status": "accepted"}
    assert test_runs.enqueue.call_args.args[0].card_id == "c1"
