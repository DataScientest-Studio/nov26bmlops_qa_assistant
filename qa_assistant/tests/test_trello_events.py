import base64
import hashlib
import hmac

from backend.adapters.trello.models import parse_event, signature, verify_signature

CALLBACK = "https://host.example/trello/webhook"


def move(before="in progress", after="Ready for test", action_id="a1"):
    return {"action": {"id": action_id, "type": "updateCard",
                       "memberCreator": {"username": "salar"},
                       "data": {"card": {"id": "c1"}, "listBefore": {"name": before},
                                "listAfter": {"name": after}}}}


def test_a_card_move_becomes_an_event():
    event = parse_event(move())

    assert (event.kind, event.card_id, event.member) == ("card_moved", "c1", "salar")
    assert (event.list_before, event.list_after, event.action_id) == ("in progress", "Ready for test", "a1")


def test_an_added_label_becomes_an_event():
    payload = {"action": {"id": "a2", "type": "addLabelToCard",
                          "memberCreator": {"username": "serhat"},
                          "data": {"card": {"id": "c1"}, "label": {"name": "Refinement_Completed"}}}}

    event = parse_event(payload)

    assert (event.kind, event.label, event.member) == (
        "label_added", "Refinement_Completed", "serhat"
    )


def test_other_actions_and_malformed_payloads_are_not_events():
    other = {"action": {"id": "a3", "type": "commentCard", "data": {"card": {"id": "c1"}}}}
    renamed = {"action": {"id": "a4", "type": "updateCard",
                          "data": {"card": {"id": "c1"}, "old": {"name": "x"}}}}
    unnamed_label = {"action": {"id": "a5", "type": "addLabelToCard",
                                "data": {"card": {"id": "c1"}, "label": {"name": ""}}}}

    for payload in (other, renamed, unnamed_label, {}, {"action": "x"}, [], None):
        assert parse_event(payload) is None


def test_signature_is_base64_hmac_sha1_of_body_and_callback_url():
    body = b'{"action": {}}'
    expected = base64.b64encode(
        hmac.new(b"secret", body + CALLBACK.encode(), hashlib.sha1).digest()).decode()

    assert signature(body, CALLBACK, "secret") == expected
    assert verify_signature(body, expected, CALLBACK, "secret")


def test_a_changed_body_url_secret_or_missing_header_is_refused():
    body = b'{"a": 1}'
    good = signature(body, CALLBACK, "secret")

    assert not verify_signature(b'{"a": 2}', good, CALLBACK, "secret")
    assert not verify_signature(body, good, CALLBACK + "/", "secret")
    assert not verify_signature(body, good, CALLBACK, "other")
    assert not verify_signature(body, None, CALLBACK, "secret")
    assert not verify_signature(body, "", CALLBACK, "secret")
