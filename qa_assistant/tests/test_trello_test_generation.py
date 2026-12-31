import ast
from dataclasses import replace

import pytest

from backend.adapters.github.pulls import ChangedFile, MemoryPullRequests
from backend.adapters.trello.client import MemoryBoard
from backend.adapters.trello.models import Attachment, BoardEvent, Card
from backend.api.assistant_api.core.schemas import GeneratedCriterionTests
from backend.api.assistant_api.rag.index import MemoryIndex
from backend.api.assistant_api.rag.models import Chunk, ChunkKind
from backend.api.assistant_api.rag.retriever import IndexRetriever
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.trello import TrelloActionStore
from backend.api.assistant_api.workflow.generation_support import unsafe_use
from backend.api.assistant_api.workflow.trello_test_generation import (
    REQUEST_PAYLOAD_BYTES,
    TrelloTestGeneration,
    WorkflowError,
    _payload_size,
    _request_for_criterion,
    validate_criterion_tests,
)

from trello_fixtures import LABELS, card, pull


TEST_CODE = (
    "def test_month_outside_range_is_rejected():\n"
    "    with pytest.raises(ValueError):\n"
    "        raise ValueError\n"
)


CASE = {"AC-107-1": "TC-01", "AC-107-2": "TC-02"}
CRITERION_TEXT = {
    "AC-107-1": "An invalid month or a limit under 100 fails before anything is downloaded.",
    "AC-107-2": "Ingesting the same source twice does not duplicate rows.",
}


def approved_case(criterion_id, case_id=None):
    return {
        "case_id": case_id or CASE[criterion_id],
        "covers": [CRITERION_TEXT[criterion_id]],
        "case": {
            "title": f"Manual case for {criterion_id}", "level": "unit",
            "preconditions": ["No network"], "steps": ["Call ingest"], "expected": "As stated.",
        },
    }


class FakeCases:
    def __init__(self):
        self.items = [approved_case("AC-107-1"), approved_case("AC-107-2")]
        self.asked = []
        self.status = {"drafts": [], "indexing": [], "failed": []}

    def review_status(self, ticket_id):
        return self.status

    def approved_cases_for_ticket(self, ticket_id):
        self.asked.append(ticket_id)
        return self.items


class FakeTicketTestWriter:
    def __init__(self, result=None):
        self.calls = []
        self.result = result

    def write(self, data):
        self.calls.append(data)
        if self.result is not None:
            return self.result
        criterion_id = data["acceptance_criteria"][0]["criterion_id"]
        if criterion_id == "AC-107-1":
            return GeneratedCriterionTests(
                imports=["import pytest"],
                tests=[{"criterion_id": criterion_id, "case_id": CASE[criterion_id], "code": TEST_CODE}],
                left_out=[],
            )
        return GeneratedCriterionTests(
            imports=[], tests=[],
            left_out=[{"criterion_id": criterion_id, "reason": "Already covered."}],
        )


class Setup:
    def __init__(self, tmp_path, *, result=None):
        self.card = card(labels=("Refinement_Completed",))
        self.cases = FakeCases()
        self.board = MemoryBoard(labels=LABELS)
        self.board.add_card(self.card)
        self.pulls = MemoryPullRequests()
        self.pulls.add(
            pull(),
            {
                "tests/conftest.py": "import pytest\n",
                "services/pipeline/flow.py": (
                    "def ingest(month, limit):\n"
                    "    if not 1 <= month <= 12:\n"
                    "        raise ValueError\n"
                ),
            },
        )
        self.writer = FakeTicketTestWriter(result)
        self.index = MemoryIndex()
        self.index.upsert(
            [
                Chunk(
                    key="source|services/pipeline/flow.py|ingest",
                    kind=ChunkKind.SOURCE,
                    source="services/pipeline/flow.py",
                    version="v1",
                    content_hash="a" * 64,
                    symbol="ingest",
                    module="services.pipeline.flow",
                    text="def ingest(month, limit): invalid months raise ValueError",
                ),
                Chunk(
                    key="test|tests/test_pipeline.py|test_month",
                    kind=ChunkKind.TEST,
                    source="tests/test_pipeline.py",
                    version="v1",
                    content_hash="b" * 64,
                    symbol="test_month_is_rejected",
                    text="def test_month_is_rejected(): assert invalid month raises ValueError",
                ),
                Chunk(
                    key="spec|docs/FUNCTIONAL_SPEC.md|3",
                    kind=ChunkKind.SPEC,
                    source="docs/FUNCTIONAL_SPEC.md",
                    version="v1",
                    content_hash="c" * 64,
                    section="3",
                    text="An invalid month is rejected before ingestion.",
                ),
            ]
        )
        self.actions = TrelloActionStore(Database(tmp_path / "workflow.sqlite3"))
        self.automation = TrelloTestGeneration(
            board=self.board,
            pulls=self.pulls,
            test_writer=self.writer,
            actions=self.actions,
            retriever=IndexRetriever(self.index),
            cases=self.cases,
            secrets=("SECRET-TOKEN",),
        )
        self.event = BoardEvent(
            "move-1",
            "card_moved",
            "c1",
            "serhat",
            list_before="In Progress",
            list_after="Ready for test",
        )


@pytest.fixture
def setup(tmp_path):
    return Setup(tmp_path)


def test_ticket_ac_diff_and_retrieval_context_go_directly_to_test_writer(setup):
    assert setup.automation.handle(setup.event) == "tests_ready"

    request = setup.writer.calls[0]
    assert request["acceptance_criteria"] == [
        {
            "criterion_id": "AC-107-1",
            "text": "An invalid month or a limit under 100 fails before anything is downloaded.",
        },
    ]
    assert setup.writer.calls[1]["acceptance_criteria"][0]["criterion_id"] == "AC-107-2"
    assert "AC-107-2" not in request["card"]["description"]
    assert setup.writer.calls[1]["previously_generated_tests"][0]["code"] == TEST_CODE
    assert request["pull_request"]["files"][0]["patch"].startswith("@@")
    assert request["retrieved_current_source"][0]["symbol"] == "ingest"
    assert request["retrieved_existing_tests"][0]["symbol"] == "test_month_is_rejected"
    assert request["specification"][0]["section"] == "3"
    assert "approved_scenarios" not in request and "code_review" not in request
    assert [item["case_id"] for item in request["approved_test_cases"]] == ["TC-01"]
    assert setup.cases.asked == ["TX-107"]
    assert setup.pulls.published[0]["branch"] == "qa-assistant/tx-107-tests-aaaaaaa"
    assert setup.pulls.published[0]["base"] == "feature/ingest"
    assert "AC-107-1" in setup.pulls.published[0]["files"][
        "tests/test_tx_107_acceptance_criteria.py"
    ]
    content = setup.pulls.published[0]["files"]["tests/test_tx_107_acceptance_criteria.py"]
    assert "# ticket: TX-107 criterion: AC-107-1 case: TC-01 report: " in content
    assert "No generated test is marked with: TC-02." in setup.pulls.published[0]["body"]
    assert "Refinement_Completed" in setup.board.card("c1").labels
    assert "Test_Gen_Completed" in setup.board.card("c1").labels
    assert "Test_Gen_In_Progress" not in setup.board.card("c1").labels
    assert "did not run" in setup.board.comments[-1][1]


def test_duplicate_delivery_generates_and_publishes_once(setup):
    assert setup.automation.handle(setup.event) == "tests_ready"
    assert setup.automation.handle(setup.event) == "duplicate"

    assert len(setup.writer.calls) == 2
    assert len(setup.pulls.published) == 1


@pytest.mark.parametrize(
    "labels,attachments,reason",
    [
        ((), (card().attachments[0],), "Refinement_Completed"),
        (("Refinement_Completed",), (), "exactly one GitHub pull request"),
        (
            ("Refinement_Completed",),
            (
                card().attachments[0],
                Attachment("second PR", "https://github.com/acme/taxi/pull/8"),
            ),
            "exactly one GitHub pull request",
        ),
    ],
)
def test_a_missing_prerequisite_is_explained_on_the_card(setup, labels, attachments, reason):
    setup.board.add_card(Card(
        setup.card.id, setup.card.name, setup.card.desc, setup.card.list_name, labels, attachments,
    ))

    assert setup.automation.handle(setup.event) == "not_ready"
    assert setup.writer.calls == [] and setup.pulls.published == []
    assert reason in setup.board.comments[-1][1]
    assert setup.actions.status(setup.event.action_id) == "done"


def test_nothing_is_generated_without_an_approved_case(setup):
    setup.cases.items = []

    assert setup.automation.handle(setup.event) == "not_ready"
    assert setup.writer.calls == []
    assert "approved test case" in setup.board.comments[-1][1]


def test_a_criterion_without_an_approved_case_is_left_out(setup):
    setup.cases.items = [approved_case("AC-107-1")]

    assert setup.automation.handle(setup.event) == "tests_ready"
    assert len(setup.writer.calls) == 1
    assert "AC-107-2 was left out: It has no approved test case." in setup.board.comments[-1][1]


def test_a_case_approved_for_an_older_criterion_text_does_not_count(setup):
    changed = approved_case("AC-107-1")
    changed["covers"] = ["An invalid month fails."]
    setup.cases.items = [changed]

    assert setup.automation.handle(setup.event) == "not_ready"


def _one_test(**fields):
    return GeneratedCriterionTests(
        imports=["import pytest"],
        tests=[{"criterion_id": "AC-107-1", "code": TEST_CODE, **fields}],
        left_out=[],
    )


@pytest.mark.parametrize("fields", [{"case_id": "TC-99"}, {}])
def test_a_test_must_follow_an_approved_case_or_say_why_not(setup, fields):
    setup.cases.items = [approved_case("AC-107-1")]
    setup.writer.result = _one_test(**fields)

    assert setup.automation.handle(setup.event) == "failed"
    assert setup.pulls.published == []


def test_an_extra_test_is_marked_for_the_reviewer(setup):
    setup.cases.items = [approved_case("AC-107-1")]
    setup.writer.result = _one_test(extra_reason="The change also touches retries.")

    assert setup.automation.handle(setup.event) == "tests_ready"
    published = setup.pulls.published[0]
    content = published["files"]["tests/test_tx_107_acceptance_criteria.py"]
    assert "case: none report: " in content
    assert "# extra test, check the expected result: The change also touches retries." in content
    assert "1 extra test(s) follow no approved case" in published["body"]


def test_tests_already_in_the_branch_are_not_written_over(setup):
    setup.pulls.add(pull(), {"tests/test_tx_107_acceptance_criteria.py": "# reviewed\n"})

    assert setup.automation.handle(setup.event) == "tests_ready"
    assert list(setup.pulls.published[0]["files"]) == [
        "tests/test_tx_107_acceptance_criteria_aaaaaaa.py"
    ]


def test_a_stored_job_is_run_after_a_restart(setup):
    assert setup.automation.enqueue(setup.event) == "queued"
    setup.actions.start(setup.event.action_id)

    setup.automation.run_pending()
    setup.automation.run_pending()

    assert setup.actions.status(setup.event.action_id) == "done"
    assert len(setup.pulls.published) == 1


@pytest.mark.parametrize("code", [
    "import os\n",
    "from os import environ\n",
    "import subprocess\n",
    "import requests as http\n",
    "from requests import get\n",
    "import requests\ndef test_a():\n    requests.get('http://x')\n",
    "def test_a():\n    send = flow.requests.get\n    send('http://x')\n",
    "def test_a(monkeypatch):\n    monkeypatch.setattr(flow, 'x', flow.requests.get)\n",
    "from services.pipeline.flow import requests\n",
    "def test_a():\n    __import__('os')\n",
    "def test_a():\n    open('.env').read()\n",
    "def test_a():\n    flow.os.getenv('TOKEN')\n",
    "def test_a():\n    flow.requests.get('http://x')\n",
    "def test_a():\n    ().__class__.__subclasses__()\n",
    "@pytest.mark.skip\ndef test_a():\n    pass\n",
    "def test_a():\n    pytest.skip('later')\n",
])
def test_unsafe_code_is_named(code):
    assert unsafe_use(ast.parse(code))


@pytest.mark.parametrize("code", [
    "import json\nfrom services.pipeline import flow\n",
    "import requests\ndef test_a(monkeypatch):\n    monkeypatch.setattr(requests, 'get', fake)\n",
    "def test_a():\n    raise flow.requests.exceptions.ConnectionError('down')\n",
    "def test_a(monkeypatch, tmp_path):\n    monkeypatch.setattr(flow.requests, 'get', fake)\n",
    "def test_a(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n",
])
def test_ordinary_test_code_is_allowed(code):
    assert unsafe_use(ast.parse(code)) is None


def test_a_model_criterion_not_on_the_ticket_fails_before_publication(setup):
    setup.writer.result = GeneratedCriterionTests(
        imports=["import pytest"],
        tests=[{"criterion_id": "AC-999-1", "code": TEST_CODE}],
        left_out=[],
    )

    assert setup.automation.handle(setup.event) == "failed"

    assert setup.pulls.published == []
    assert "Test_Gen_Error" in setup.board.card("c1").labels
    assert "Review_Error" not in setup.board.card("c1").labels
    assert "not on the ticket" in setup.board.comments[-1][1]


def test_missing_pytest_import_is_added_and_validated_before_publication(setup):
    class Writer:
        def __init__(self):
            self.calls = []

        def write(self, data):
            self.calls.append(data)
            criterion_id = data["acceptance_criteria"][0]["criterion_id"]
            if criterion_id == "AC-107-1":
                return GeneratedCriterionTests(
                    imports=["from services.pipeline.flow import ingest"],
                    tests=[{"criterion_id": criterion_id, "case_id": CASE[criterion_id], "code": (
                        "def test_invalid_month():\n"
                        "    with pytest.raises(ValueError):\n"
                        "        ingest(month=13, limit=200)\n"
                    )}],
                    left_out=[],
                )
            return GeneratedCriterionTests(
                imports=[], tests=[],
                left_out=[{"criterion_id": criterion_id, "reason": "Already covered."}],
            )

    writer = Writer()
    setup.automation._tests = writer
    assert setup.automation.handle(setup.event) == "tests_ready"
    content = setup.pulls.published[0]["files"]["tests/test_tx_107_acceptance_criteria.py"]
    assert "import pytest\n" in content
    assert "from services.pipeline.flow import ingest\n" in content
    assert len(writer.calls) == 2


@pytest.mark.parametrize("repair_succeeds", [True, False])
def test_other_missing_names_are_repaired_once_within_budget(setup, repair_succeeds):
    class Writer:
        def __init__(self):
            self.calls = []

        def write(self, data):
            self.calls.append(data)
            criterion_id = data["acceptance_criteria"][0]["criterion_id"]
            if criterion_id == "AC-107-2":
                return GeneratedCriterionTests(
                    imports=[], tests=[],
                    left_out=[{"criterion_id": criterion_id, "reason": "Already covered."}],
                )
            code = "def test_value():\n    assert missing == 1\n"
            if "problems_to_fix" in data and repair_succeeds:
                code = "def test_value():\n    missing = 1\n    assert missing == 1\n"
            return GeneratedCriterionTests(
                imports=[], tests=[{"criterion_id": criterion_id, "case_id": CASE[criterion_id], "code": code}], left_out=[],
            )

    writer = Writer()
    setup.automation._tests = writer
    outcome = setup.automation.handle(setup.event)

    assert outcome == ("tests_ready" if repair_succeeds else "failed")
    assert len(setup.pulls.published) == (1 if repair_succeeds else 0)
    repair = writer.calls[1]
    assert "missing" in repair["problems_to_fix"][0]
    assert "assert missing == 1" in repair["previous_answer"]["tests"][0]["code"]
    assert _payload_size(repair) <= REQUEST_PAYLOAD_BYTES
    assert len(writer.calls) == 3  # the second criterion is still attempted


@pytest.mark.parametrize("repair_succeeds", [True, False])
@pytest.mark.parametrize("extra", [
    "def helper():\n    return 1\n\n",
    "import pytest\n\n",
    "class Helper:\n    pass\n\n",
])
def test_non_test_top_level_code_is_repaired_once_before_publication(setup, repair_succeeds, extra):
    class Writer:
        def __init__(self):
            self.calls = []

        def write(self, data):
            self.calls.append(data)
            criterion_id = data["acceptance_criteria"][0]["criterion_id"]
            if criterion_id == "AC-107-2":
                return GeneratedCriterionTests(
                    imports=[], tests=[],
                    left_out=[{"criterion_id": criterion_id, "reason": "Already covered."}],
                )
            prefix = "" if "problems_to_fix" in data and repair_succeeds else extra
            return GeneratedCriterionTests(
                imports=[],
                tests=[{"criterion_id": criterion_id, "case_id": CASE[criterion_id],
                        "code": prefix + "def test_value():\n    assert True\n"}],
                left_out=[],
            )

    writer = Writer()
    setup.automation._tests = writer
    assert setup.automation.handle(setup.event) == ("tests_ready" if repair_succeeds else "failed")
    assert len(setup.pulls.published) == (1 if repair_succeeds else 0)
    assert "only top-level test functions" in writer.calls[1]["problems_to_fix"][0]
    assert _payload_size(writer.calls[1]) <= REQUEST_PAYLOAD_BYTES
    assert len(writer.calls) == 3  # the second criterion is still attempted


def test_large_invalid_answer_is_regenerated_without_exceeding_request_budget(setup):
    class Writer:
        def __init__(self):
            self.calls = []

        def write(self, data):
            self.calls.append(data)
            criterion_id = data["acceptance_criteria"][0]["criterion_id"]
            if criterion_id == "AC-107-2":
                return GeneratedCriterionTests(
                    imports=[], tests=[],
                    left_out=[{"criterion_id": criterion_id, "reason": "Already covered."}],
                )
            extra = "" if "problems_to_fix" in data else (
                "def helper():\n    return 1\n\n#" + "x" * 13000 + "\n"
            )
            return GeneratedCriterionTests(
                imports=[],
                tests=[{"criterion_id": criterion_id, "case_id": CASE[criterion_id],
                        "code": extra + "def test_value():\n    assert True\n"}],
                left_out=[],
            )

    writer = Writer()
    setup.automation._tests = writer
    assert setup.automation.handle(setup.event) == "tests_ready"
    assert "previous_answer" not in writer.calls[1]
    assert "only top-level test functions" in writer.calls[1]["problems_to_fix"][0]
    assert _payload_size(writer.calls[1]) <= REQUEST_PAYLOAD_BYTES


def test_forbidden_operations_get_one_correction_and_are_never_published(setup):
    setup.writer.result = GeneratedCriterionTests(
        imports=[],
        tests=[{"criterion_id": "AC-107-1", "case_id": "TC-01",
                "code": "def test_value():\n    exec('pass')\n"}],
        left_out=[],
    )
    assert setup.automation.handle(setup.event) == "failed"
    # The first answer and one correction per criterion, then nothing more.
    assert [c["acceptance_criteria"][0]["criterion_id"] for c in setup.writer.calls] == [
        "AC-107-1", "AC-107-1", "AC-107-2", "AC-107-2",
    ]
    assert "'exec'" in setup.writer.calls[1]["problems_to_fix"][0]
    assert not setup.pulls.published


def test_fork_pr_fails_before_calling_the_test_writer(setup):
    setup.pulls.add(pull(head_repo="contributor/taxi"))

    assert setup.automation.handle(setup.event) == "failed"

    assert setup.writer.calls == []
    assert setup.pulls.published == []
    assert "Fork pull requests are not supported" in setup.board.comments[-1][1]


def test_missing_github_write_access_fails_before_calling_the_test_writer(setup):
    setup.pulls.can_write = False

    assert setup.automation.handle(setup.event) == "failed"

    assert setup.writer.calls == []
    assert setup.pulls.published == []
    assert "GITHUB_TOKEN is not set" in setup.board.comments[-1][1]
    assert "Test_Gen_Error" in setup.board.card("c1").labels
    assert "Review_Error" not in setup.board.card("c1").labels
    assert "Test_Gen_In_Progress" not in setup.board.card("c1").labels


def test_retry_clears_test_generation_error_without_clearing_review_error(setup):
    setup.board.update_labels("c1", add=("Review_Error",))
    setup.pulls.can_write = False
    assert setup.automation.handle(setup.event) == "failed"
    assert "Test_Gen_Error" in setup.board.card("c1").labels

    setup.pulls.can_write = True
    retry = BoardEvent(
        "move-2", "card_moved", "c1", "serhat",
        list_before="In Progress", list_after="Ready for test",
    )
    assert setup.automation.handle(retry) == "tests_ready"
    labels = setup.board.card("c1").labels
    assert "Test_Gen_Error" not in labels
    assert "Review_Error" in labels
    assert "Test_Gen_Completed" in labels


def test_request_budget_keeps_each_context_type_and_handles_unicode():
    criterion = {"criterion_id": "AC-107-1", "text": "A criterion."}
    changed = replace(
        pull(), files=(ChangedFile("services/pipeline/flow.py", "modified", "ç" * 10000),)
    )
    long_text = "ç" * 10000
    request = _request_for_criterion(
        card(), criterion, changed,
        [{"source": "spec", "text": long_text}],
        [{"path": "services/pipeline/flow.py", "content": long_text}],
        {
            "source": [{"source": "source", "text": long_text}],
            "tests": [{"source": "tests", "text": long_text}],
        },
        long_text,
        GeneratedCriterionTests(imports=[], tests=[], left_out=[]),
    )

    assert _payload_size(request) <= REQUEST_PAYLOAD_BYTES
    assert request["pull_request"]["files"][0]["patch"]
    assert request["source_files_at_pull_head"][0]["content"]
    assert request["retrieved_existing_tests"][0]["text"]
    assert request["retrieved_current_source"][0]["text"]
    assert request["specification"][0]["text"]
    assert request["conftest"]
    assert request["pull_request"]["files"][0]["truncated"]
    assert request["source_files_at_pull_head"][0]["shortened"]
    assert request["retrieved_existing_tests"][0]["shortened"]
    assert request["conftest_shortened"]


def test_changed_python_context_is_not_displaced_by_workflow_or_docstring(setup):
    criterion = {"criterion_id": "AC-107-3", "text": "Quarantined rows are stored with their reason."}
    changed = replace(
        pull(),
        body="Changes to ingestion. " * 35,
        files=(
            ChangedFile(".github/workflows/test.yml", "modified", "@@\n+name: TaxiFare tests\n"),
            ChangedFile(
                "services/pipeline/flow.py", "modified",
                "@@ def ingest(year, month, limit):\n"
                '+    quarantined.to_sql("quarantine_trips", conn)\n',
            ),
        ),
    )
    setup.pulls.add(changed, {
        "services/pipeline/taxi_validation.py": '"""' + "documentation " * 300 + '"""\n',
        "services/pipeline/flow.py": (
            '"""' + "documentation " * 300 + '"""\n'
            "def unrelated():\n    return None\n\n"
            "def ingest(year, month, limit):\n"
            "    quarantined = prepare_with_quarantine()\n"
            '    quarantined.to_sql("quarantine_trips", conn)\n'
        ),
    })
    specification = [{
        "source": "docs/FUNCTIONAL_SPEC.md",
        "text": "Validation is in services/pipeline/taxi_validation.py.",
    }]
    sources = setup.automation._source_files(changed, specification, criterion["text"])
    realistic_card = replace(
        card(),
        desc=(
            "### Story\n\nAs a data engineer, I want ingestion to be safe to retry.\n\n"
            "### Acceptance criteria\n\n"
            "- AC-107-3: Quarantined rows are stored with their reason.\n\n"
            "### Reference\n\n"
            "- [§3 Ingestion](https://github.com/acme/taxi/blob/main/"
            "docs/FUNCTIONAL_SPEC.md#3-ingestion-ingest-task)"
        ),
    )
    request = _request_for_criterion(
        realistic_card, criterion, changed, specification, sources,
        {"source": [], "tests": []}, "", GeneratedCriterionTests(imports=[], tests=[], left_out=[]),
    )

    assert _payload_size(request) <= REQUEST_PAYLOAD_BYTES
    assert request["pull_request"]["files"][0]["path"] == "services/pipeline/flow.py"
    assert 'quarantine_trips' in request["pull_request"]["files"][0]["patch"]
    assert request["source_files_at_pull_head"][0]["path"] == "services/pipeline/flow.py"
    assert "def ingest(year, month, limit):" in request["source_files_at_pull_head"][0]["content"]
    assert 'quarantine_trips' in request["source_files_at_pull_head"][0]["content"]


def test_relevant_function_body_and_patch_hunk_survive_long_prefix(setup):
    criterion = {"criterion_id": "AC-107-3", "text": "Quarantined rows are stored with their reason."}
    changed = replace(pull(), files=(ChangedFile(
        "services/pipeline/flow.py", "modified",
        "@@ -1,2 +1,2 @@\n" + "+unrelated = 1\n" * 600
        + '@@ -90,2 +90,2 @@\n+quarantined.to_sql("quarantine_trips", conn)\n',
    ),))
    setup.pulls.add(changed, {"services/pipeline/flow.py": (
        "def ingest(year, month, limit):\n"
        + "    quarantined = prepare()\n" * 4
        + "    unrelated = 1\n" * 100
        + '    quarantined.to_sql("quarantine_trips", conn)\n'
    )})
    sources = setup.automation._source_files(changed, [], criterion["text"])
    request = _request_for_criterion(
        card(), criterion, changed, [], sources, {"source": [], "tests": []},
        "", GeneratedCriterionTests(imports=[], tests=[], left_out=[]),
    )
    assert _payload_size(request) <= REQUEST_PAYLOAD_BYTES
    assert "quarantine_trips" in request["pull_request"]["files"][0]["patch"]
    assert "def ingest(" in request["source_files_at_pull_head"][0]["content"]
    assert "quarantine_trips" in request["source_files_at_pull_head"][0]["content"]


def test_all_omitted_criteria_are_reported_on_card(setup):
    class Writer:
        def write(self, data):
            criterion_id = data["acceptance_criteria"][0]["criterion_id"]
            return GeneratedCriterionTests(
                imports=[], tests=[],
                left_out=[{"criterion_id": criterion_id, "reason": "No callable in context."}],
            )

    setup.automation._tests = Writer()
    assert setup.automation.handle(setup.event) == "failed"
    assert not setup.pulls.published
    comment = setup.board.comments[-1][1]
    assert "AC-107-1" in comment and "AC-107-2" in comment
    assert "No callable in context." in comment


def test_oversized_mandatory_context_fails_instead_of_truncating_criteria():
    criterion = {"criterion_id": "AC-107-1", "text": "x" * REQUEST_PAYLOAD_BYTES}
    with pytest.raises(WorkflowError, match="too large"):
        _request_for_criterion(
            card(), criterion, pull(), [], [], {"source": [], "tests": []}, "",
            GeneratedCriterionTests(imports=[], tests=[], left_out=[]),
        )


def test_duplicate_function_names_across_batches_prevent_publication(setup):
    class DuplicateWriter:
        def write(self, data):
            return GeneratedCriterionTests(
                imports=["import pytest"],
                tests=[{"criterion_id": data["acceptance_criteria"][0]["criterion_id"],
                        "case_id": CASE[data["acceptance_criteria"][0]["criterion_id"]],
                        "code": TEST_CODE}],
                left_out=[],
            )

    setup.automation._tests = DuplicateWriter()
    assert setup.automation.handle(setup.event) == "failed"
    assert setup.pulls.published == []
    assert "duplicate function" in setup.board.comments[-1][1]


def test_identical_test_bodies_with_different_names_are_rejected():
    with pytest.raises(WorkflowError, match="duplicate test behavior"):
        validate_criterion_tests(
            GeneratedCriterionTests(
                imports=[],
                tests=[
                    {"criterion_id": "AC-107-1", "code": "def test_first():\n    assert 1 == 1"},
                    {"criterion_id": "AC-107-2", "code": "def test_second():\n    assert 1 == 1"},
                ],
                left_out=[],
            ),
            [
                {"criterion_id": "AC-107-1", "text": "Criterion one."},
                {"criterion_id": "AC-107-2", "text": "Criterion two."},
            ],
        )


def test_batch_cannot_claim_a_different_ticket_criterion(setup):
    setup.writer.result = GeneratedCriterionTests(
        imports=[],
        tests=[{"criterion_id": "AC-107-2", "code": "def test_second():\n    assert True"}],
        left_out=[],
    )
    assert setup.automation.handle(setup.event) == "failed"
    assert setup.pulls.published == []


def test_test_output_must_have_a_ticket_criterion_and_a_pytest_function():
    with pytest.raises(WorkflowError, match="not on the ticket"):
        validate_criterion_tests(
            GeneratedCriterionTests(
                imports=[],
                tests=[{"criterion_id": "AC-999-1", "code": TEST_CODE}],
                left_out=[],
            ),
            [{"criterion_id": "AC-107-1", "text": "A stated criterion."}],
        )


def test_test_output_must_account_for_every_ticket_criterion():
    with pytest.raises(WorkflowError, match="did not generate tests or explain why"):
        validate_criterion_tests(
            GeneratedCriterionTests(
                imports=["import pytest"],
                tests=[{"criterion_id": "AC-107-1", "code": TEST_CODE}],
                left_out=[],
            ),
            [
                {"criterion_id": "AC-107-1", "text": "Criterion one."},
                {"criterion_id": "AC-107-2", "text": "Criterion two."},
            ],
        )


def test_code_in_the_imports_list_gets_one_correction_attempt(setup):
    setup.cases.items = [approved_case("AC-107-1")]

    class Writer:
        def __init__(self):
            self.calls = []

        def write(self, data):
            self.calls.append(data)
            extra = [] if "problems_to_fix" in data else ["value = 1"]
            return GeneratedCriterionTests(
                imports=["import pytest", *extra],
                tests=[{"criterion_id": "AC-107-1", "case_id": "TC-01", "code": TEST_CODE}],
                left_out=[],
            )

    writer = Writer()
    setup.automation._tests = writer

    assert setup.automation.handle(setup.event) == "tests_ready"
    assert "something other than imports" in writer.calls[1]["problems_to_fix"][0]


@pytest.mark.parametrize("corrected", [True, False])
def test_a_refused_import_gets_one_correction_and_stays_refused(setup, corrected):
    setup.cases.items = [approved_case("AC-107-1")]

    class Writer:
        def __init__(self):
            self.calls = []

        def write(self, data):
            self.calls.append(data)
            fixed = corrected and "problems_to_fix" in data
            return GeneratedCriterionTests(
                imports=["import pytest"] if fixed else ["import pytest", "import subprocess"],
                tests=[{"criterion_id": "AC-107-1", "case_id": "TC-01", "code": TEST_CODE}],
                left_out=[],
            )

    writer = Writer()
    setup.automation._tests = writer

    assert setup.automation.handle(setup.event) == ("tests_ready" if corrected else "failed")
    assert len(writer.calls) == 2
    assert len(setup.pulls.published) == (1 if corrected else 0)


def test_a_refused_criterion_does_not_discard_the_others(setup):
    class Writer:
        def write(self, data):
            criterion_id = data["acceptance_criteria"][0]["criterion_id"]
            code = TEST_CODE
            if criterion_id == "AC-107-2":
                code = "def test_other():\n    open('.env')\n"
            return GeneratedCriterionTests(
                imports=["import pytest"],
                tests=[{"criterion_id": criterion_id, "case_id": CASE[criterion_id],
                        "code": code}],
                left_out=[],
            )

    setup.automation._tests = Writer()

    assert setup.automation.handle(setup.event) == "tests_ready"
    content = setup.pulls.published[0]["files"]["tests/test_tx_107_acceptance_criteria.py"]
    assert "AC-107-1" in content and "open(" not in content
    assert "AC-107-2 was left out: A generated test uses 'open'" in setup.board.comments[-1][1]


def _listed(imports):
    return GeneratedCriterionTests(
        imports=imports,
        tests=[{"criterion_id": "AC-1-1", "code": "def test_a():\n    assert flow and pytest\n"}],
        left_out=[],
    )


def test_bare_module_names_become_import_statements():
    _, imports, _ = validate_criterion_tests(
        _listed(["pytest", "services.pipeline.flow as flow"]), [{"criterion_id": "AC-1-1"}]
    )
    assert imports == ["import pytest", "import services.pipeline.flow as flow"]


@pytest.mark.parametrize("entry", ["os", "subprocess as pytest", "print('x')"])
def test_a_bare_name_still_passes_the_filter(entry):
    with pytest.raises(WorkflowError):
        validate_criterion_tests(_listed(["pytest", entry]), [{"criterion_id": "AC-1-1"}])


def test_refused_code_is_corrected_once_and_checked_again(setup):
    refused = GeneratedCriterionTests(
        imports=["import pytest"],
        tests=[{"criterion_id": "AC-107-1", "case_id": "TC-01",
                "code": "def test_value():\n    exec('pass')\n"}],
        left_out=[],
    )
    answers = [refused, refused.model_copy(update={"tests": [
        refused.tests[0].model_copy(update={"code": TEST_CODE.strip()})
    ]})]
    write = setup.writer.write

    def corrected(data):
        setup.writer.result = answers.pop(0) if answers else GeneratedCriterionTests(
            imports=[], tests=[],
            left_out=[{"criterion_id": "AC-107-2", "reason": "Not testable here."}],
        )
        return write(data)

    setup.writer.write = corrected

    assert setup.automation.handle(setup.event) == "tests_ready"
    content = "".join(setup.pulls.published[0]["files"].values())
    assert "exec" not in content and "test_month_outside_range_is_rejected" in content


@pytest.mark.parametrize("state", ["drafts", "indexing", "failed"])
def test_nothing_is_generated_while_the_case_review_is_unfinished(setup, state):
    setup.cases.status[state] = ["TC-09"]

    assert setup.automation.handle(setup.event) == "not_ready"

    assert setup.writer.calls == [] and setup.pulls.published == []
    assert "TC-09" in setup.board.comments[-1][1]


SHARED = (
    "def test_invalid_month():\n    assert 13 > 12\n\n\n"
    "def test_small_limit():\n    assert 50 < 100\n"
)


class SharedBlockWriter:
    """Puts two tests in one item first; separates them when asked, if told to."""

    def __init__(self, separates):
        self.separates, self.calls = separates, []

    def write(self, data):
        self.calls.append(data)
        parts = SHARED.split("\n\n\n")
        if "problems_to_fix" in data and self.separates:
            tests = [("TC-01", parts[0]), ("TC-02", parts[1])]
        else:
            tests = [("TC-01", SHARED)]
        return GeneratedCriterionTests(imports=[], left_out=[], tests=[
            {"criterion_id": "AC-107-1", "case_id": case_id, "code": code}
            for case_id, code in tests
        ])


@pytest.mark.parametrize("separates", [True, False])
def test_each_test_is_marked_even_when_the_model_shares_one_item(setup, separates):
    setup.cases.items = [approved_case("AC-107-1"), approved_case("AC-107-1", "TC-02")]
    writer = SharedBlockWriter(separates)
    setup.automation._tests = writer

    assert setup.automation.handle(setup.event) == "tests_ready"

    published = setup.pulls.published[0]
    content = published["files"]["tests/test_tx_107_acceptance_criteria.py"]
    ast.parse(content)
    assert len(writer.calls) == 2
    assert content.count("# aigen\n") == 2
    assert content.count("def test_") == 2
    assert ("case: TC-02" in content) is separates
    assert ("check which case it follows" in content) is not separates
    assert ("No generated test is marked with: TC-02" in published["body"]) is not separates
