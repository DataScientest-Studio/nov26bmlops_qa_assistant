import pytest

from backend.adapters.github.pulls import ChangedFile, GitHubError, MemoryPullRequests
from backend.adapters.trello.client import MemoryBoard
from backend.adapters.trello.models import Attachment, BoardEvent
from backend.api.assistant_api.core.schemas import ScenarioSet
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.trello import TrelloActionStore
from backend.api.assistant_api.workflow.trello import SECTION_TITLE, TrelloAutomation, WorkflowError

from trello_fixtures import (
    LABELS,
    FakeReviewer,
    FakeScenarios,
    FakeSpec,
    FakeTests,
    card,
    pull,
    scenario,
)


class Setup:
    def __init__(self, tmp_path, *, reviewer=None, scenarios=None, tests=None, the_card=None, the_pull=None,
                 spec=None, can_write=True, files=None):
        self.board = MemoryBoard(labels=LABELS)
        self.board.add_card(the_card or card())
        self.pulls = MemoryPullRequests(can_write=can_write)
        self.pulls.add(the_pull or pull(), {
            "tests/conftest.py": "import pytest\n",
            "services/pipeline/flow.py": "def ingest(month, limit):\n    ...\n", **(files or {})})
        self.spec = spec
        self.reviewer = reviewer or FakeReviewer()
        self.scenarios = scenarios or FakeScenarios()
        self.tests = tests or FakeTests()
        self.actions = TrelloActionStore(Database(tmp_path / "db.sqlite3"))
        self.automation = TrelloAutomation(
            board=self.board, pulls=self.pulls, reviewer=self.reviewer, scenario_writer=self.scenarios,
            test_writer=self.tests, actions=self.actions, spec=spec, secrets=("SECRET-TOKEN",))
        self.counter = 0

    def move(self, before="In Progress", after="Ready for test"):
        self.counter += 1
        return self.automation.handle(BoardEvent(
            f"m{self.counter}", "card_moved", "c1", "salar", list_before=before, list_after=after))

    def approve(self, member="serhat", label="Refinement_Completed"):
        self.counter += 1
        return self.automation.handle(BoardEvent(
            f"l{self.counter}", "label_added", "c1", member, label=label))

    @property
    def card(self):
        return self.board.card("c1")

    @property
    def labels(self):
        return set(self.card.labels)


@pytest.fixture
def setup(tmp_path):
    return Setup(tmp_path)


def test_a_card_moved_to_ready_for_test_is_reviewed_and_gets_scenarios(setup):
    assert setup.move() == "scenarios_ready"

    assert setup.labels == {"TC_Gen_Completed"}
    transitions = [(add, remove) for _, add, remove in setup.board.label_history]
    assert [add for add, _ in transitions if add] == [
        ("Reviewing",), ("TC_Gen_In_Progress",), ("TC_Gen_Completed",)]
    assert setup.card.desc.startswith("### Story")
    assert SECTION_TITLE in setup.card.desc and "### S1 Month 13 is refused" in setup.card.desc
    assert "Refinement_Completed" in setup.board.comments[-1][1]


def test_the_model_receives_the_card_and_the_diff_as_data(setup):
    setup.move()

    sent = setup.reviewer.calls[0]
    assert "AC-107-1" in sent["card"]["description"]
    assert sent["pull_request"]["files"][0]["patch"].startswith("@@")
    assert setup.scenarios.calls[0]["code_review"]["summary"]


def test_other_moves_and_other_labels_are_ignored(setup):
    assert setup.move(before="To Do") == "ignored"
    assert setup.move(before="in progress") == "ignored"
    assert setup.move(after="Done") == "ignored"
    assert setup.approve(label="Reviewing") == "ignored"
    assert setup.board.label_history == [] and setup.reviewer.calls == []


def test_a_duplicate_delivery_is_handled_once(setup):
    event = BoardEvent("same", "card_moved", "c1", "salar", list_before="In Progress",
                       list_after="Ready for test")

    assert setup.automation.handle(event) == "scenarios_ready"
    assert setup.automation.handle(event) == "duplicate"
    assert len(setup.reviewer.calls) == 1


def test_legacy_automation_logs_start_completion_and_duplicates(setup, caplog):
    import logging

    event = BoardEvent("same", "card_moved", "c1", "salar", list_before="In Progress",
                       list_after="Ready for test")
    with caplog.at_level(logging.INFO, logger="qa_assistant.trello"):
        setup.automation.handle(event)
        setup.automation.handle(event)
    assert "Trello automation started action_id=same card_id=c1" in caplog.text
    assert "Trello PR review started card_id=c1" in caplog.text
    assert "Trello scenario generation started card_id=c1" in caplog.text
    assert "Trello automation completed action_id=same card_id=c1 outcome=scenarios_ready" in caplog.text
    assert "Trello automation duplicate action_id=same card_id=c1" in caplog.text


def test_a_card_without_a_pull_request_gets_an_error_label_and_a_clear_comment(tmp_path):
    setup = Setup(tmp_path, the_card=card(attachments=()))

    assert setup.move() == "failed"

    assert setup.labels == {"Review_Error"}
    assert "attach" in setup.board.comments[-1][1].lower()
    assert setup.reviewer.calls == []


def test_a_github_link_that_is_not_a_pull_request_is_explained(tmp_path):
    spec = Attachment("TX-107", "https://github.com/acme/taxi/blob/main/docs/FUNCTIONAL_SPEC.md#3")
    setup = Setup(tmp_path, the_card=card(attachments=(spec,)))

    assert setup.move() == "failed"

    assert "none is a pull request page" in setup.board.comments[-1][1]
    assert setup.labels == {"Review_Error"}


def test_a_pull_request_on_another_host_is_not_used(tmp_path):
    setup = Setup(tmp_path, the_card=card(attachments=(Attachment("x", "https://evil.example/o/r/pull/1"),)))

    assert setup.move() == "failed"
    assert setup.labels == {"Review_Error"}


def test_a_second_review_replaces_the_section_and_resets_the_labels(setup):
    setup.move()
    setup.board.update_labels("c1", add=("Refinement_Completed",))

    setup.move()

    assert setup.card.desc.count(SECTION_TITLE) == 1
    assert setup.labels == {"TC_Gen_Completed"}


def test_legacy_automation_preserves_format_error_through_review_and_test_generation(tmp_path):
    setup = Setup(tmp_path, the_card=card(labels=("Format_Error",)))

    assert setup.move() == "scenarios_ready"
    assert "Format_Error" in setup.labels
    assert setup.approve() == "tests_ready"
    assert "Format_Error" in setup.labels


def test_a_card_that_is_already_being_reviewed_is_left_alone(tmp_path):
    setup = Setup(tmp_path, the_card=card(labels=("Reviewing",)))

    assert setup.move() == "already_running"
    assert setup.reviewer.calls == []


def test_ambiguous_criteria_give_questions_and_no_scenario(tmp_path):
    result = ScenarioSet(scenarios=[], questions=["What latency, at which percentile?"])
    setup = Setup(tmp_path, scenarios=FakeScenarios(result))

    assert setup.move() == "blocked"

    assert setup.labels == {"blocked"}
    assert "What latency, at which percentile?" in setup.card.desc
    assert "TC_Gen_Completed" not in setup.labels


def test_scenarios_for_criteria_the_card_does_not_have_are_dropped(tmp_path):
    result = ScenarioSet(scenarios=[scenario("S1"), scenario("S2", "AC-999-1"), scenario("S1")], questions=[])
    setup = Setup(tmp_path, scenarios=FakeScenarios(result))

    setup.move()

    assert "### S1" in setup.card.desc and "AC-999-1" not in setup.card.desc.split(SECTION_TITLE)[1]


def test_a_failing_model_step_reports_the_type_but_not_the_message(tmp_path):
    setup = Setup(tmp_path, reviewer=FakeReviewer(error=RuntimeError("key SECRET-TOKEN rejected")))

    assert setup.move() == "failed"

    comment = setup.board.comments[-1][1]
    assert "RuntimeError" in comment and "SECRET-TOKEN" not in comment
    assert setup.labels == {"Review_Error"}


def test_a_gateway_rejection_as_prompt_injection_is_explained_on_the_card(tmp_path):
    error = RuntimeError("Error code: 400 - Rejected message. This is a prompt injection attack.")
    setup = Setup(tmp_path, reviewer=FakeReviewer(error=error))

    assert setup.move() == "failed"

    comment = setup.board.comments[-1][1]
    assert "possible prompt injection" in comment and "maintainer" in comment
    assert setup.labels == {"Review_Error"}


def test_secrets_are_removed_from_messages_shown_on_the_card(tmp_path):
    setup = Setup(tmp_path, reviewer=FakeReviewer(error=WorkflowError("token SECRET-TOKEN is bad")))

    setup.move()

    assert "SECRET-TOKEN" not in setup.board.comments[-1][1]


def test_human_approval_writes_tests_and_opens_a_pull_request(setup):
    setup.move()

    assert setup.approve() == "tests_ready"

    published = setup.pulls.published[0]
    assert published["branch"] == "qa-assistant/tx-107-tests" and published["base"] == "feature/ingest"
    content = published["files"]["tests/test_tx_107_scenarios.py"]
    assert content.startswith("# aigen")
    assert "# ticket: TX-107 criterion: AC-107-1 case: S1 report: " in content
    assert "import pytest" in content and "def test_month_13_is_refused" in content
    assert "serhat" in published["body"] and "did not run" in published["body"]
    assert published["url"] in setup.board.comments[-1][1]
    assert setup.labels == {"Test_Gen_Completed"}


def test_the_test_step_shows_its_own_label_while_it_runs(setup):
    setup.move()
    setup.approve()

    added = [add for _, add, _ in setup.board.label_history]
    assert ("Test_Gen_In_Progress",) in added and added[-1] == ("Test_Gen_Completed",)


def test_edits_a_person_made_to_the_scenarios_are_what_the_tests_come_from(setup):
    setup.move()
    edited = setup.card.desc.replace("ValueError before any download", "ValueError naming the month")
    setup.board.set_description("c1", edited)

    setup.approve()

    assert "ValueError naming the month" in setup.tests.calls[0]["approved_scenarios"]


def test_approval_before_the_scenarios_are_ready_starts_nothing(setup):
    assert setup.approve() == "not_ready"

    assert setup.pulls.published == [] and setup.tests.calls == []
    assert "TC_Gen_Completed" in setup.board.comments[-1][1]


def test_a_second_approval_does_not_open_a_second_pull_request(setup):
    setup.move()
    setup.approve()

    assert setup.approve() == "already_running"
    assert len(setup.pulls.published) == 1


@pytest.mark.parametrize("code,imports", [
    ("@pytest.mark.skip\ndef test_a():\n    assert True\n", ["import pytest"]),
    ("def test_a():\n    eval('1')\n", []),
    ("def test_a():\n    subprocess.run(['ls'])\n", ["import subprocess"]),
    ("def test_a(:\n", []),
    ("x = 1\n", []),
    ("def test_a():\n    assert True\n", ["x = 1"]),
    ("def test_a():\n    assert True\n", ["import socket"]),
])
def test_unsafe_or_broken_generated_code_is_never_published(tmp_path, code, imports):
    setup = Setup(tmp_path, tests=FakeTests(code=code, imports=imports))
    setup.move()

    assert setup.approve() == "failed"

    assert setup.pulls.published == []
    assert setup.labels == {"Review_Error", "TC_Gen_Completed"}


@pytest.mark.parametrize("scenario_id,criterion", [("S9", "AC-107-1"), ("S1", "AC-999-9")])
def test_a_test_must_name_an_approved_scenario_and_a_real_criterion(tmp_path, scenario_id, criterion):
    setup = Setup(tmp_path, tests=FakeTests(scenario_id=scenario_id, criterion=criterion))
    setup.move()

    assert setup.approve() == "failed"
    assert setup.pulls.published == []


def test_a_pull_request_from_a_fork_gets_an_error_not_a_push(tmp_path):
    setup = Setup(tmp_path, the_pull=pull(head_repo="someone/taxi"))
    setup.move()

    assert setup.approve() == "failed"
    assert "fork" in setup.board.comments[-1][1]


FLOW = (
    "def ingest(month, limit):\n    \"\"\"Load one month.\"\"\"\n    if not 1 <= month <= 12:\n"
    "        raise ValueError('Invalid month or row limit')\n"
)


def test_the_test_writer_gets_the_code_under_test_and_the_specification(tmp_path):
    setup = Setup(tmp_path, spec=FakeSpec(), files={"services/pipeline/flow.py": FLOW})
    setup.move()

    setup.approve()

    sent = setup.tests.calls[0]
    assert sent["source_files"][0]["path"] == "services/pipeline/flow.py"
    assert "def ingest" in sent["source_files"][0]["content"]
    assert sent["specification"][0]["section"] == "3"
    assert "AC-107-1" in setup.spec.calls[0][0]
    assert setup.scenarios.calls[0]["specification"][0]["heading"] == "Ingestion"


def test_a_missing_specification_service_does_not_stop_the_flow(tmp_path):
    setup = Setup(tmp_path, spec=FakeSpec(error=RuntimeError("meilisearch is down")))

    assert setup.move() == "scenarios_ready"
    assert setup.approve() == "tests_ready"
    assert setup.tests.calls[0]["specification"] == []


def test_when_no_test_can_be_written_the_card_shows_the_reason_for_each_scenario(tmp_path):
    reasons = [("S1", "the function ingest is not in the payload")]
    setup = Setup(tmp_path, tests=FakeTests(none=True, left_out=reasons))
    setup.move()

    assert setup.approve() == "failed"

    comment = setup.board.comments[-1][1]
    assert "S1: the function ingest is not in the payload" in comment
    assert setup.pulls.published == []


def test_a_scenario_without_a_reason_is_reported_as_such(tmp_path):
    setup = Setup(tmp_path, tests=FakeTests(none=True))
    setup.move()

    setup.approve()

    assert "S1: the model gave no reason" in setup.board.comments[-1][1]


def test_a_failed_test_step_can_be_retried_by_adding_the_label_again(tmp_path):
    setup = Setup(tmp_path, tests=FakeTests(none=True))
    setup.move()
    assert setup.approve() == "failed"

    assert setup.labels == {"TC_Gen_Completed", "Review_Error"}
    assert "add Refinement_Completed again" in setup.board.comments[-1][1]
    setup.automation._tests = FakeTests()

    assert setup.approve() == "tests_ready"
    assert setup.labels == {"Test_Gen_Completed"}


def test_scenarios_without_a_test_are_listed_on_the_card_and_in_the_pull_request(tmp_path):
    two = ScenarioSet(scenarios=[scenario("S1"), scenario("S2", "AC-107-2")], questions=[])
    setup = Setup(tmp_path, scenarios=FakeScenarios(two),
                  tests=FakeTests(left_out=[("S2", "its expected result is not stated")]))
    setup.move()

    assert setup.approve() == "tests_ready"

    assert "S2 was left out: its expected result is not stated" in setup.board.comments[-1][1]
    assert "S2: its expected result is not stated" in setup.pulls.published[0]["body"]


def test_without_a_github_token_the_tests_are_posted_on_the_card(tmp_path):
    setup = Setup(tmp_path, can_write=False)
    setup.move()

    assert setup.approve() == "tests_ready_without_pull_request"

    comment = setup.board.comments[-1][1]
    assert "no pull request was opened" in comment and "def test_month_13_is_refused" in comment
    assert "# aigen" in comment and setup.pulls.published == []
    assert setup.labels == {"Test_Gen_Completed"}


def test_a_long_source_file_is_cut_to_signatures_and_the_named_function():
    from backend.api.assistant_api.workflow.trello import excerpt

    source = "def helper(a):\n    \"\"\"Helps.\"\"\"\n" + "    x = 1\n" * 50 + "\ndef ingest(m):\n    return m\n"

    short = excerpt(source, 200, "S1 calls ingest")

    assert "def helper(a):" in short and "x = 1" not in short
    assert "def ingest(m):\n    return m" in short


def test_source_files_are_never_test_files(tmp_path):
    setup = Setup(tmp_path, spec=FakeSpec(), files={"services/pipeline/flow.py": FLOW,
                                                    "tests/conftest.py": "x = 1\n"})
    setup.move()
    setup.approve()

    assert [item["path"] for item in setup.tests.calls[0]["source_files"]] == ["services/pipeline/flow.py"]


def test_a_pull_request_without_python_source_fails_fast_before_any_model_call(tmp_path):
    workflow_only = pull()
    object.__setattr__(workflow_only, "files", (ChangedFile(".github/workflows/x.yml", "added", "+a"),))
    setup = Setup(tmp_path, the_pull=workflow_only, spec=FakeSpec(passages=[]))

    setup.move()
    assert "Warning: this pull request changes no Python source" in setup.board.comments[-1][1]

    assert setup.approve() == "failed"

    assert setup.tests.calls == []
    comment = setup.board.comments[-1][1]
    assert ".github/workflows/x.yml" in comment and "Attach the pull request that implements" in comment
    assert setup.labels == {"TC_Gen_Completed", "Review_Error"}


def test_when_the_push_is_refused_the_written_tests_are_kept_on_the_card_and_the_step_can_be_retried(tmp_path):
    setup = Setup(tmp_path)
    setup.move()

    def refuse(*args, **kwargs):
        raise GitHubError("GitHub answered 403 for POST /git/refs")

    setup.pulls.publish = refuse

    assert setup.approve() == "failed"

    comments = [text for _, text in setup.board.comments]
    assert any("could not be pushed" in text and "def test_month_13_is_refused" in text for text in comments)
    assert "403" in comments[-1] and "no pull request could be opened" in comments[-1]
    assert setup.labels == {"TC_Gen_Completed", "Review_Error"}


class SequenceTests:
    """Writer that returns prepared answers in turn and remembers each request."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def write(self, data):
        self.calls.append(data)
        return self.answers.pop(0)


def generated(code, imports=("import pytest",), left_out=()):
    from backend.api.assistant_api.core.schemas import GeneratedTest, GeneratedTests, LeftOutScenario

    return GeneratedTests(
        imports=list(imports),
        tests=[GeneratedTest(scenario_id="S1", criterion_id="AC-107-1", code=code)],
        left_out=[LeftOutScenario(scenario_id=a, reason=b) for a, b in left_out])


UNDEFINED = "def test_a():\n    flow.ingest.fn(2024, 13, 100)\n"
DEFINED = "def test_a():\n    flow = type('F', (), {})\n    assert flow\n"


def test_names_that_nothing_defines_trigger_one_repair_round(tmp_path):
    writer = SequenceTests(generated(UNDEFINED), generated(DEFINED))
    setup = Setup(tmp_path, tests=writer)
    setup.move()

    assert setup.approve() == "tests_ready"

    assert len(writer.calls) == 2
    assert "S1 uses flow" in writer.calls[1]["problems_to_fix"][0]
    assert writer.calls[1]["previous_answer"]["tests"][0]["code"] == UNDEFINED
    assert "flow = type" in setup.pulls.published[0]["files"]["tests/test_tx_107_scenarios.py"]


def test_a_test_that_still_uses_undefined_names_is_left_out_with_the_reason(tmp_path):
    writer = SequenceTests(generated(UNDEFINED), generated(UNDEFINED))
    setup = Setup(tmp_path, tests=writer)
    setup.move()

    assert setup.approve() == "failed"

    comment = setup.board.comments[-1][1]
    assert "S1: its test uses names that are not imported or defined: flow" in comment
    assert setup.pulls.published == [] and len(writer.calls) == 2


def test_imports_fixtures_builtins_and_local_names_are_not_reported(tmp_path):
    code = ("def test_a(tmp_path, monkeypatch):\n    data = [len(str(tmp_path))]\n"
            "    monkeypatch.setenv('A', 'b')\n    assert pd.DataFrame(data) is not None\n")
    writer = SequenceTests(generated(code, imports=("import pandas as pd", "import pytest")))
    setup = Setup(tmp_path, tests=writer)
    setup.move()

    assert setup.approve() == "tests_ready" and len(writer.calls) == 1
