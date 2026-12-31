# QA Assistant Sequence Diagrams

These diagrams expand [UC-07, UC-15, and UC-22](./use-cases.md). They show
the main paths and selected failure cases; optional Done-ticket synchronization
and some retry and recovery details are omitted for readability. List names
shown below are the defaults. The ticket test run and real monitoring flows
are shown separately.

## UC-07: Review a Trello card

Prerequisites: Trello ticket review and model-backed review are enabled.

```mermaid
sequenceDiagram
    autonumber
    actor QA as QA user
    participant Trello
    participant API as Assistant API
    participant DB as Workflow SQLite
    participant Worker as Ticket review worker
    participant RAG as RAG retriever
    participant LLM as Model via LiteLLM

    QA->>Trello: Move card from Draft to To Do
    Trello->>API: Send signed webhook
    API->>API: Verify signature and transition
    API->>Trello: Fetch card and labels
    Trello-->>API: Card details
    alt Refinement_Completed is present
        API-->>Trello: Ignore review event
    else Card is eligible
        API->>DB: Queue review by action ID
        API-->>Trello: Accept webhook
        Worker->>DB: Claim review job
        Worker->>Trello: Fetch card
        alt Ticket format is invalid
            Worker->>DB: Save format reminder
            Worker->>Trello: Post format reminder
            Worker->>Trello: Add Format_Error and move to Draft
        else Ticket format is valid
            Worker->>Trello: Apply Reviewing label
            Worker->>RAG: Retrieve specification and related Done tickets
            RAG-->>Worker: Available context
            Worker->>LLM: Request ticket assessment
            LLM-->>Worker: Assessment or failure
            alt Questions need answers
                Worker->>DB: Persist review and comment
                Worker->>Trello: Post review comment
                Worker->>Trello: Apply Needs_Answers and move to Draft
            else No clarification questions
                Worker->>DB: Persist review and comment
                Worker->>Trello: Apply AI_Approved
                Worker->>Trello: Post review comment
            else Review is blocked or fails
                Worker->>DB: Persist blocked review or failure outcome
                Worker->>Trello: Apply Review_Error and move to Draft
            end
        end
    end
```

An uncertain comment delivery is not automatically repeated. A failed
label/list update can be retried after fixing its cause without rerunning the
model. `AI_Approved` does not replace human review.
A blocked or failed review can stop before the model is called.

## UC-15: Generate manual test cases

Prerequisites: Trello, model-backed workflows and RAG are enabled.

```mermaid
sequenceDiagram
    autonumber
    actor QA as QA user
    participant Trello
    participant API as Assistant API
    participant DB as Workflow SQLite
    participant Worker as Manual test-case worker
    participant RAG as RAG retriever
    participant LLM as Model via LiteLLM
    participant UI as Streamlit
    participant Index as Meilisearch

    QA->>Trello: Move card from To Do to In Progress
    Trello->>API: Send signed webhook
    API->>API: Verify signature
    alt Workflow is not available
        API-->>Trello: Return 503
    else Workflow is available
        API->>DB: Queue generation by action ID
        API-->>Trello: Accept webhook
        Worker->>DB: Claim generation job
        Worker->>Trello: Fetch current card and labels
        alt Card has left In Progress
            Worker->>DB: Mark stale job completed
        else Refinement_Completed is missing
            Worker->>Trello: Comment with retry instructions
        else Card is eligible
            Worker->>Trello: Apply TC_Gen_In_Progress
            Worker->>DB: Load approved cases for ticket
            alt All criteria are already covered
                Worker->>DB: Save already-covered outcome
                Worker->>Trello: Comment on existing coverage
            else Some criteria need cases
                opt Card references specification sections
                    Worker->>RAG: Retrieve referenced specification context
                    RAG-->>Worker: Available passages
                end
                Worker->>LLM: Request cases for uncovered criteria
                LLM-->>Worker: Cases and questions
                Worker->>Worker: Validate cases and evidence
                Worker->>DB: Save valid drafts, questions and outcome
                Worker->>Trello: Post generation result
                alt Valid drafts exist
                    Worker->>Trello: Apply TC_Gen_Completed
                    QA->>UI: Review and optionally edit drafts
                    loop Every draft
                        QA->>UI: Approve or reject
                        UI->>API: Submit decision
                        API->>API: Check the user is an approver
                        API->>DB: Save decision, queue indexing and label check
                    end
                    Worker->>DB: Claim index job
                    Worker->>Index: Index approved case
                    Worker->>DB: Record indexing result
                    Worker->>Trello: Apply TC_Review_Completed and list criteria without a case
                else No cases returned
                    Worker->>Trello: Apply blocked
                else No generated case passes validation
                    Worker->>Trello: Apply Review_Error
                end
            end
        end
    end
```

Generation errors can also result in `Review_Error`. `TC_Gen_Completed`
means the drafts are ready for review; `TC_Review_Completed` means every draft has a
decision, the approved cases are indexed and at least one criterion has one. Index failures
are reported on the card and can be retried in Streamlit.

## UC-22: Generate pytest tests from approved cases

Prerequisites: Trello and RAG are enabled, the model is configured, and the
GitHub token can publish branches and pull requests in the target repository.

```mermaid
sequenceDiagram
    autonumber
    actor QA as QA user
    participant Trello
    participant API as Assistant API
    participant DB as Workflow SQLite
    participant Worker as Test-generation worker
    participant GitHub
    participant RAG as RAG retriever
    participant LLM as Model via LiteLLM
    participant CI as GitHub Actions

    QA->>Trello: Move card from In Progress to Ready for test
    Trello->>API: Send signed webhook
    API->>API: Verify signature and transition
    API->>DB: Store the job by action ID
    API-->>Trello: Accept webhook
    Worker->>DB: Take the oldest unfinished job
    Worker->>Trello: Fetch card, labels and attachments
    alt Card has left Ready for test
        Worker->>DB: Mark job done without generation
    else Card is in Ready for test
      alt Label or single PR attachment is missing
        Worker->>Trello: Comment with what is missing
      else Prerequisites are present
        Worker->>DB: Load approved cases for the ticket
        alt No criterion has an approved case
            Worker->>Trello: Comment that cases need approval
        else At least one criterion has an approved case
        Worker->>Trello: Apply Test_Gen_In_Progress
        Worker->>GitHub: Fetch PR details and diff
        loop For each criterion with an approved case
            Worker->>RAG: Retrieve spec, source and test context
            Worker->>GitHub: Fetch relevant source files at PR head
            Worker->>LLM: Request tests for the approved cases
            LLM-->>Worker: Tests or omission reason
            Worker->>Worker: Validate and optionally request one correction
        end
        Worker->>GitHub: Publish branch and PR targeting the PR branch
        GitHub->>CI: Trigger configured PR checks
        Worker->>Trello: Comment with PR link and omissions, apply Test_Gen_Completed
        QA->>GitHub: Review the tests and merge before Done
        end
      end
    end
```

A failure applies `Test_Gen_Error` and is explained on the card. The assistant
does not execute or merge generated tests. A restart continues stored jobs; an
open test PR is returned as it is instead of being written again.

The same card move independently queues a test run of the attached PR when
`TICKET_TEST_REPOSITORY` is set, as shown below. That run does not wait for the
generated test PR to be merged.

## Run unit tests for the attached PR

Prerequisites: Trello is enabled, `TICKET_TEST_REPOSITORY` is configured, and the
ticket-test workflow and GitHub token are set up as described in the
[assistant documentation](../README.QA_ASSISTANT.md).

```mermaid
sequenceDiagram
    autonumber
    actor QA as QA user
    participant Trello
    participant API as Assistant API
    participant DB as Workflow SQLite
    participant Worker as Ticket-test worker
    participant GitHub
    participant CI as GitHub Actions

    QA->>Trello: Move card from In Progress to Ready for test
    Trello->>API: Send signed webhook
    API->>API: Verify signature and transition
    API->>DB: Queue ticket-test job by action ID
    Note over API,DB: Test generation is also queued independently
    API-->>Trello: Accept webhook
    Worker->>DB: Read queued job
    Worker->>Trello: Fetch current card and attachments
    alt Card has left Ready for test
        Worker->>DB: Mark job done
    else Missing, multiple, fork or wrong-repository PR
        Worker->>Trello: Explain why tests were not run
    else Eligible PR
        Worker->>GitHub: Fetch attached PR head SHA
        Worker->>GitHub: Dispatch workflow on main with head SHA
        GitHub->>CI: Run workflow, checkout SHA and execute TaxiFare tests
        loop Until completion or timeout
            Worker->>GitHub: Poll run status
            GitHub-->>Worker: Run status
        end
        CI-->>GitHub: Conclusion and optional JUnit artifact
        Worker->>GitHub: Read result, report and open generated PRs
        Worker->>Trello: Comment result, counts and run link
    end
```

The ticket run checks the attached PR head, not an unmerged generated test PR.
When available, the comment identifies open generated test PRs that were not
included. The comment also reports a missing test report, failed dispatch or
timeout when applicable; the run conclusion comes from GitHub.

## Monitoring and alerts

Prerequisites: the optional real monitoring stack is running. Meilisearch and
TEI metrics are available when the RAG services are running.

```mermaid
sequenceDiagram
    autonumber
    actor User as Operator
    participant Targets as Assistant API, RAG services and cAdvisor
    participant Prom as Prometheus
    participant Grafana

    loop Every 15 seconds
        Prom->>Targets: Scrape metrics
        Targets-->>Prom: Metrics or scrape failure
    end
    loop Every minute
        Grafana->>Prom: Evaluate provisioned alert queries
        Prom-->>Grafana: Metric values or no data
        Grafana->>Grafana: Apply thresholds and rule waiting periods
    end
    User->>Grafana: Open dashboards or Alerting
    Grafana->>Prom: Query dashboard metrics
    Prom-->>Grafana: Time series
    Grafana-->>User: Show metrics and alert states
    Note over Grafana,User: No notification contact point is configured
```

The rules cover API and RAG availability, HTTP and LLM errors, LLM latency and
estimated cost. For the isolated presentation environment, see the
[synthetic monitoring demo](./synthetic-monitoring-demo.md).
