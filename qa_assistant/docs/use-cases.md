# QA Assistant Use Cases

This catalogue describes the workflows implemented in the QA Assistant. Some
integrations and model-backed features require explicit configuration; the
legacy code tools are hidden in the UI by default. See the
[assistant documentation](../README.QA_ASSISTANT.md) for setup and limitations,
the [component diagram](./architecture.md) for the system overview, and the
[sequence diagrams](./sequence-diagrams.md) for the main Trello workflows.

## Users and interface

| ID | Use case | Trigger and outcome |
| --- | --- | --- |
| UC-01 | Register and sign in | A user registers or signs in through Streamlit. The authentication service issues a token after successful login. |
| UC-02 | Verify a session | The assistant API verifies the bearer token for protected requests with the authentication service. |
| UC-03 | View history | A signed-in user views their own previous interactions in the History page. |
| UC-04 | Chat | A signed-in user converses with the assistant using their own conversation thread. |
| UC-05 | Use legacy code tools | When enabled in the UI, a user can analyze code, generate or explain tests, or run the complete pipeline. Generated tests are returned as text, not executed. |

Sources: [Streamlit application](../frontend/app.py),
[authentication checks](../backend/api/assistant_api/routes/common.py).

## Ticket review

| ID | Use case | Trigger and outcome |
| --- | --- | --- |
| UC-06 | Review a catalogue ticket | A user requests a review in Streamlit. The ticket comes from the local catalogue, not directly from GitHub. |
| [UC-07](./sequence-diagrams.md#uc-07-review-a-trello-card) | Review a Trello card | A card moves from Draft to To Do. If it does not have `Refinement_Completed` and Trello review is enabled, the assistant queues a review. |
| UC-08 | Review a GitHub Project issue | An issue moves from Draft to Backlog in the configured project. If GitHub review is enabled, the assistant queues a review. |
| UC-09 | Validate ticket format | An invalid title or missing required ticket content produces a format reminder instead of a model review. |
| UC-10 | Identify clarification questions | When model-backed review is enabled, the model assesses ticket requirements against retrieved specification context and returns findings and questions. |
| UC-11 | Apply review outcome | For Trello, questions lead to `Needs_Answers` and Draft; no questions lead to `AI_Approved`. GitHub uses its corresponding workflow labels and project status. |
| UC-12 | Recover from a review error | A blocked review receives an error outcome. A failed label or list update can be retried after fixing its cause without rerunning the model. |
| UC-13 | Compare prompt versions | An operator selects `v1`, `v2`, or `v3`; the chosen version is stored with new model reviews and shown in their comments. |
| UC-14 | Inspect and rate evidence | A user can inspect a finding's available specification evidence and submit helpful or not-helpful feedback. |

`AI_Approved` does not replace human review, and no findings do not establish
that a ticket is correct or complete.

Sources: [Trello webhook](../backend/api/assistant_api/routes/trello.py),
[GitHub webhook](../backend/api/assistant_api/routes/github_webhook.py),
[review service](../backend/api/assistant_api/workflow/service.py).

## Manual test cases

| ID | Use case | Trigger and outcome |
| --- | --- | --- |
| [UC-15](./sequence-diagrams.md#uc-15-generate-manual-test-cases) | Generate manual test cases | A card with `Refinement_Completed` moves from To Do to In Progress. The assistant generates draft cases for uncovered acceptance criteria. |
| UC-16 | Handle a missing prerequisite | If `Refinement_Completed` is missing, generation is skipped and the card receives retry guidance. |
| UC-17 | Reuse existing coverage | If approved cases associated with the ticket already cover every criterion, no new draft is generated and the card receives an explanation. |
| UC-18 | Review and decide on drafts | A listed approver reviews, edits, approves or rejects draft cases in Streamlit; `TC_Review_Completed` is added once every draft has a decision, the approved cases are indexed and a current criterion has one. Criteria without one are listed on the card. |
| UC-19 | Index an approved case | Approval queues Meilisearch indexing. Index status is visible in the UI, and failed indexing can be retried. |
| UC-20 | Check or link duplicates | Through the API, a user can check a draft against approved cases and link it to a matching case. These actions are not currently exposed in the Streamlit UI. |
| UC-21 | Clear manual case data | An operator explicitly confirms `make flush-test-cases` to remove manual cases and their related records and index documents. |

Sources: [manual test-case workflow](../README.QA_ASSISTANT.md#manual-test-cases),
[test-case API](../backend/api/assistant_api/routes/test_cases.py).

## Pytest generation from approved cases

| ID | Use case | Trigger and outcome |
| --- | --- | --- |
| [UC-22](./sequence-diagrams.md#uc-22-generate-pytest-tests-from-approved-cases) | Start test generation | A card moves from In Progress to Ready for test with `Refinement_Completed`, exactly one GitHub PR attachment, a finished case review and at least one approved case. |
| UC-23 | Collect PR and RAG context | The assistant gathers acceptance criteria, approved cases, the attached PR's diff and head source, and retrieved specification and test context. |
| UC-24 | Generate tests per criterion | The writer produces pytest tests that follow the approved cases, or a reason for omitting a criterion. |
| UC-25 | Validate generated code | The assistant checks syntax, names, criterion and case IDs, and disallowed operations; certain invalid outputs get one correction attempt. |
| UC-26 | Publish a test PR | Valid tests are committed to a separate `qa-assistant/<ticket>-tests-<commit>` branch, and a PR targets the attached PR's head branch. |
| UC-27 | Handle generation failure | A generation or publishing failure applies `Test_Gen_Error` and reports the failure on the card. |
| UC-28 | Run and review tests | GitHub Actions runs checks for the generated PR; a human reviews the tests and merges them before Done. |
| UC-32 | Run the ticket's unit tests | The same move runs the unit tests of the attached PR and comments counts and failing test names on the card. |

The assistant does not execute or merge generated tests. Publishing supports
same-repository PRs, not fork PRs.

Sources: [pytest generation workflow](../backend/api/assistant_api/workflow/trello_test_generation.py),
[GitHub Actions workflow](../../.github/workflows/test.yml).

## RAG, documents, and operations

| ID | Use case | Trigger and outcome |
| --- | --- | --- |
| UC-29 | Index knowledge sources | An operator runs `make ingest` to index the specification, application source, and existing tests in Meilisearch. |
| UC-30 | Synchronize completed tickets | Done tickets from enabled GitHub and Trello integrations are synchronized; invalid tickets are excluded. |
| UC-31 | Retrieve context | Reviews and test generation retrieve relevant indexed context using lexical or, when configured, hybrid retrieval. |
| UC-32 | Manage documents | A maintainer adds, edits, or deletes documents; revisions and audit records are retained. |
| UC-33 | Monitor the system | Users inspect the Monitoring page; optional Grafana shows dashboards and alerts from Prometheus metrics. |
| UC-34 | Evaluate retrieval | Retrieval evaluation runs locally or through the GitHub Actions evaluation workflow. |
| UC-35 | Fall back to another model | When configured, LiteLLM can use a fallback model; the assistant records available usage and fallback metrics. |

Sources: [RAG documentation](../README.QA_ASSISTANT.md#retrieval-ingestion-and-search),
[document management](../README.QA_ASSISTANT.md#documents),
[monitoring](../README.QA_ASSISTANT.md#optional-monitoring).
