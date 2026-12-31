import pytest
import requests

from backend.adapters.github.pulls import GitHubClient, GitHubError, parse_pull_url
from backend.adapters.trello.client import MemoryBoard, TrelloClient
from backend.adapters.trello.models import TrelloError

from trello_fixtures import FakeResponse, FakeSession, card, pull

BASE = "https://t.test/1"
CARD_ROW = {"id": "c1", "name": "TX-107", "desc": "text", "idList": "L2", "shortLink": "abc",
            "labels": [{"name": "Reviewing"}, {"name": ""}],
            "attachments": [{"name": "PR", "url": "https://github.com/acme/taxi/pull/7"}]}
BOARD_LABELS = [{"id": "l1", "name": "Reviewing"}, {"id": "l2", "name": "TC_Gen_In_Progress"}]


def client(routes):
    session = FakeSession(BASE, routes)
    return TrelloClient("KEY", "TOKEN", "b1", session=session, base_url=BASE), session


def test_a_card_is_read_with_its_list_labels_and_attachments():
    trello, session = client({
        ("GET", "/cards/c1"): FakeResponse(data=CARD_ROW),
        ("GET", "/boards/b1/lists"): FakeResponse(data=[{"id": "L2", "name": "Ready for test"}])})

    result = trello.card("c1")

    assert (result.list_name, result.labels, result.short_link) == ("Ready for test", ("Reviewing",), "abc")
    assert result.attachments[0].url.endswith("/pull/7")


def test_credentials_travel_in_the_header_not_in_the_url():
    trello, session = client({("GET", "/cards/c1"): FakeResponse(data=CARD_ROW),
                              ("GET", "/boards/b1/lists"): FakeResponse(data=[])})
    trello.card("c1")

    assert all("KEY" not in path and "TOKEN" not in path for _, path, _ in session.calls)
    assert "TOKEN" in trello._headers["Authorization"]


def test_labels_are_added_and_removed_by_name_and_only_when_needed():
    trello, session = client({
        ("GET", "/cards/c1"): FakeResponse(data=CARD_ROW),
        ("GET", "/boards/b1/lists"): FakeResponse(data=[{"id": "L2", "name": "x"}]),
        ("GET", "/boards/b1/labels"): FakeResponse(data=BOARD_LABELS),
        ("DELETE", "/cards/c1/idLabels/l1"): FakeResponse(data={}),
        ("POST", "/cards/c1/idLabels"): FakeResponse(data={})})

    trello.update_labels("c1", add=("TC_Gen_In_Progress", "Reviewing"), remove=("Reviewing", "Test_Gen_Completed"))

    writes = [(m, p, k.get("json")) for m, p, k in session.calls if m != "GET"]
    assert writes == [("DELETE", "/cards/c1/idLabels/l1", None),
                      ("POST", "/cards/c1/idLabels", {"value": "l2"})]


def test_a_label_missing_on_the_board_is_reported():
    trello, _ = client({
        ("GET", "/cards/c1"): FakeResponse(data=CARD_ROW),
        ("GET", "/boards/b1/lists"): FakeResponse(data=[]),
        ("GET", "/boards/b1/labels"): FakeResponse(data=BOARD_LABELS)})

    with pytest.raises(TrelloError, match="no label named 'Nope'"):
        trello.update_labels("c1", add=("Nope",))


def test_missing_target_label_does_not_remove_existing_labels():
    trello, session = client({
        ("GET", "/cards/c1"): FakeResponse(data=CARD_ROW),
        ("GET", "/boards/b1/lists"): FakeResponse(data=[]),
        ("GET", "/boards/b1/labels"): FakeResponse(data=BOARD_LABELS),
        ("DELETE", "/cards/c1/idLabels/l1"): FakeResponse(data={}),
    })

    with pytest.raises(TrelloError, match="Needs Answers"):
        trello.update_labels("c1", add=("Needs Answers",), remove=("Reviewing",))

    assert not [call for call in session.calls if call[0] != "GET"]


def test_add_label_if_absent_reports_whether_it_was_added():
    trello, session = client({
        ("GET", "/cards/c1"): FakeResponse(data=CARD_ROW),
        ("GET", "/boards/b1/lists"): FakeResponse(data=[]),
        ("GET", "/boards/b1/labels"): FakeResponse(data=BOARD_LABELS),
        ("POST", "/cards/c1/idLabels"): FakeResponse(data={}),
    })

    assert trello.add_label_if_absent("c1", "Reviewing") is False
    assert trello.add_label_if_absent("c1", "TC_Gen_In_Progress") is True
    writes = [(method, kwargs.get("json")) for method, _, kwargs in session.calls if method != "GET"]
    assert writes == [("POST", {"value": "l2"})]


def test_description_and_comment_are_sent_as_json_bodies():
    trello, session = client({("PUT", "/cards/c1"): FakeResponse(data={}),
                              ("POST", "/cards/c1/actions/comments"): FakeResponse(data={})})

    trello.set_description("c1", "new text")
    trello.add_comment("c1", "hello")

    assert [k["json"] for _, _, k in session.calls] == [{"desc": "new text"}, {"text": "hello"}]


def test_http_errors_do_not_expose_credentials():
    trello, _ = client({("GET", "/cards/c1"): FakeResponse(status=401, data={"message": "KEY TOKEN"})})

    with pytest.raises(TrelloError) as error:
        trello.card("c1")

    assert "TOKEN" not in str(error.value) and "KEY" not in str(error.value)


def test_a_network_failure_becomes_a_trello_error():
    class Broken:
        def request(self, *args, **kwargs):
            raise requests.ConnectionError("token=TOKEN")

    trello = TrelloClient("KEY", "TOKEN", "b1", session=Broken(), base_url=BASE)

    with pytest.raises(TrelloError) as error:
        trello.card("c1")

    assert "TOKEN" not in str(error.value)


def test_the_simulated_board_behaves_like_the_live_one():
    board = MemoryBoard(labels=("Reviewing", "TC_Gen_In_Progress"))
    board.add_card(card(labels=("Reviewing",)))

    board.update_labels("c1", add=("TC_Gen_In_Progress",), remove=("Reviewing",))
    board.set_description("c1", "changed")
    board.add_comment("c1", "note")

    assert board.card("c1").labels == ("TC_Gen_In_Progress",)
    assert board.card("c1").desc == "changed" and board.comments == [("c1", "note")]
    with pytest.raises(TrelloError):
        board.update_labels("c1", add=("Unknown",))


@pytest.mark.parametrize("url,expected", [
    ("https://github.com/acme/taxi/pull/7", ("acme", "taxi", 7)),
    ("https://github.com/acme/taxi/pull/7/files", ("acme", "taxi", 7)),
    ("https://github.com/acme/taxi/issues/7", None),
    ("https://evil.example/acme/taxi/pull/7", None),
    ("not a url", None)])
def test_only_github_pull_request_urls_are_accepted(url, expected):
    assert parse_pull_url(url) == expected


GH = "https://gh.test"
PR_ROW = {"html_url": "https://github.com/acme/taxi/pull/7", "title": "T", "body": None,
          "head": {"ref": "feature/ingest", "sha": "a" * 40, "repo": {"full_name": "acme/taxi"}},
          "base": {"repo": {"full_name": "acme/taxi"}}}


def github(routes):
    session = FakeSession(GH, routes)
    return GitHubClient("GHTOKEN", session=session, base_url=GH), session


def test_a_pull_request_is_read_with_its_changed_files():
    gh, _ = github({
        ("GET", "/repos/acme/taxi/pulls/7"): FakeResponse(data=PR_ROW),
        ("GET", "/repos/acme/taxi/pulls/7/files"): FakeResponse(data=[
            {"filename": "a.py", "status": "added", "patch": "+x"}, {"filename": "b.bin"}])})

    result = gh.get("https://github.com/acme/taxi/pull/7")

    assert (result.head_ref, result.head_sha[:3], result.body) == ("feature/ingest", "aaa", "")
    assert [(f.path, f.patch) for f in result.files] == [("a.py", "+x"), ("b.bin", "")]


def test_publishing_creates_the_branch_commits_the_file_and_opens_one_pull_request():
    calls = {}
    gh, session = github({
        ("GET", "/repos/acme/taxi/pulls"): FakeResponse(data=[]),
        ("GET", "/repos/acme/taxi/git/ref/heads/qa-assistant/tx-107-tests"): FakeResponse(status=404, data={}),
        ("POST", "/repos/acme/taxi/git/refs"): FakeResponse(data={}),
        ("GET", "/repos/acme/taxi/contents/tests/test_x.py"): FakeResponse(status=404, data={}),
        ("PUT", "/repos/acme/taxi/contents/tests/test_x.py"): FakeResponse(data={}),
        ("POST", "/repos/acme/taxi/pulls"): lambda kw: (calls.update(kw["json"]),
                                                       FakeResponse(data={"html_url": "https://github.com/acme/taxi/pull/9"}))[1]})

    url = gh.publish(pull(), branch="qa-assistant/tx-107-tests", files={"tests/test_x.py": "# aigen\n"},
                     title="test: x", body="body")

    assert url.endswith("/pull/9")
    assert calls["base"] == "feature/ingest" and calls["head"] == "qa-assistant/tx-107-tests"
    ref_call = next(k["json"] for m, p, k in session.calls if p.endswith("/git/refs"))
    assert ref_call == {"ref": "refs/heads/qa-assistant/tx-107-tests", "sha": "a" * 40}
    assert all("GHTOKEN" not in p for _, p, _ in session.calls)


def test_publishing_again_returns_the_open_pull_request_and_writes_nothing():
    gh, session = github({
        ("GET", "/repos/acme/taxi/pulls"): FakeResponse(data=[{"html_url": "https://github.com/acme/taxi/pull/9"}])})

    url = gh.publish(pull(), branch="b", files={"tests/t.py": "x"}, title="t", body="b")

    assert url.endswith("/pull/9")
    assert all(method == "GET" for method, _, _ in session.calls)


def _existing_branch(sha_on_branch, sha_at_head):
    return {
        ("GET", "/repos/acme/taxi/pulls"): FakeResponse(data=[]),
        ("GET", "/repos/acme/taxi/git/ref/heads/b"): FakeResponse(data={"ref": "x"}),
        ("GET", "/repos/acme/taxi/contents/tests/t.py"): lambda kw: FakeResponse(
            data={"sha": sha_on_branch if kw["params"]["ref"] == "b" else sha_at_head}),
        ("PUT", "/repos/acme/taxi/contents/tests/t.py"): FakeResponse(data={}),
        ("POST", "/repos/acme/taxi/pulls"): FakeResponse(data={"html_url": "https://github.com/acme/taxi/pull/9"}),
    }


def test_a_file_edited_on_the_branch_is_not_written_over():
    gh, session = github(_existing_branch("edited-by-reviewer", "old"))

    gh.publish(pull(), branch="b", files={"tests/t.py": "x"}, title="t", body="b")

    assert not any(method == "PUT" for method, _, _ in session.calls)


def test_a_file_untouched_since_the_reviewed_commit_is_updated():
    gh, session = github(_existing_branch("old", "old"))

    gh.publish(pull(), branch="b", files={"tests/t.py": "x"}, title="t", body="b")

    assert next(k["json"] for m, _, k in session.calls if m == "PUT")["sha"] == "old"


def test_a_pull_request_from_a_fork_is_not_written_to():
    gh, _ = github({})

    with pytest.raises(GitHubError, match="fork"):
        gh.publish(pull(head_repo="someone/taxi"), branch="b", files={}, title="t", body="b")


def test_without_a_token_pull_requests_are_read_anonymously_and_nothing_is_written():
    session = FakeSession(GH, {("GET", "/repos/acme/taxi/pulls/7"): FakeResponse(data=PR_ROW),
                               ("GET", "/repos/acme/taxi/pulls/7/files"): FakeResponse(data=[])})
    gh = GitHubClient(None, session=session, base_url=GH)

    result = gh.get("https://github.com/acme/taxi/pull/7")

    assert result.number == 7 and "Authorization" not in gh._headers
    with pytest.raises(GitHubError, match="GITHUB_TOKEN is not set"):
        gh.publish(result, branch="b", files={"tests/t.py": "x"}, title="t", body="b")
    assert not any(method != "GET" for method, _, _ in session.calls)


def test_a_private_repository_without_a_token_explains_what_is_missing():
    gh = GitHubClient(None, session=FakeSession(GH, {
        ("GET", "/repos/acme/taxi/pulls/7"): FakeResponse(status=404, data={})}), base_url=GH)

    with pytest.raises(GitHubError, match="GITHUB_TOKEN is not set"):
        gh.get("https://github.com/acme/taxi/pull/7")
