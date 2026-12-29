# Trello Workflow Sequence Diagrams

These diagrams expand [UC-07, UC-15, and UC-22](./use-cases.md). They show
the main paths and selected failure cases; optional Done-ticket synchronization
and some retry and recovery details are omitted for readability. List names
shown below are the defaults.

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

Prerequisites: Trello, model-backed workflows, and hybrid RAG are enabled.

```mermaid
sequenceDiagram
    autonumber
    actor QA as QA user
    participant Trello
    participant API as Assistant API
    participant DB as Workflow SQLite
    participant Worker as Manual test-case worker
    participant RAG as Hybrid RAG
    participant LLM as Model via LiteLLM
    participant UI as Streamlit
    participant Index as Meilisearch

    QA->>Trello: Move card from To Do to In Progress
    Trello->>API: Send signed webhook
    API->>API: Verify signature and hybrid RAG configuration
    alt Hybrid RAG is not enabled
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
                Worker->>Trello: Comment and apply TC_Gen_Completed
            else Some criteria need cases
                Worker->>DB: Drain pending indexes and check approved cases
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
                    QA->>UI: Approve a case
                    UI->>API: Submit approval
                    API->>DB: Save approval and queue indexing
                    Worker->>DB: Claim index job
                    Worker->>Index: Index approved case
                    Worker->>DB: Record indexing result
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
means the generation step completed; it does not mean a human approved every
draft. Index failures are visible in Streamlit and can be retried there.

## UC-22: Generate pytest tests from an attached PR

Prerequisites: Trello and RAG are enabled, the model is configured, and the
GitHub token can publish branches and pull requests in the target repository.

```mermaid
sequenceDiagram
    autonumber
    actor QA as QA user
    participant Trello
    participant API as Assistant API
    participant Task as Test-generation background task
    participant DB as Workflow SQLite
    participant GitHub
    participant RAG as RAG retriever
    participant LLM as Model via LiteLLM
    participant CI as GitHub Actions

    QA->>Trello: Move card from In Progress to Ready for test
    Trello->>API: Send signed webhook
    API->>API: Verify signature and transition
    API->>Trello: Fetch card, labels and attachments
    Trello-->>API: Card details
    alt Required labels or exactly one valid PR are missing
        API-->>Trello: Ignore event
    else Eligible card
        API-->>Trello: Accept webhook and schedule background task
        Task->>DB: Claim action ID
        alt Action already claimed
            Task->>Task: Skip duplicate action
        else New action
            Task->>Trello: Apply Test_Gen_In_Progress
            Task->>GitHub: Fetch attached PR details and diff
            GitHub-->>Task: PR details and changed files
            Task->>Task: Check same-repository head and configured token
            alt Fork PR or missing publishing token
                Task->>Trello: Apply Test_Gen_Error and comment
                Task->>DB: Record failure
            else Publishing is supported
                loop For each acceptance criterion
                    Task->>RAG: Retrieve spec, source and test context
                    RAG-->>Task: Available context
                    Task->>GitHub: Fetch relevant source files at PR head
                    GitHub-->>Task: Available source files
                    Task->>LLM: Request pytest tests or omission reason
                    LLM-->>Task: Generated result
                    Task->>Task: Validate and optionally request one correction
                end
                Task->>Task: Validate combined results
                alt Valid tests are available and publishing succeeds
                    Task->>GitHub: Publish branch and PR targeting attached PR branch
                    Note over GitHub,CI: Configured CI may start as soon as the PR is published
                    Task->>Trello: Comment with PR link and omissions
                    Task->>Trello: Apply Test_Gen_Completed
                    Task->>DB: Record success
                    opt GitHub Actions is triggered
                        GitHub->>CI: Push or PR event
                        CI->>CI: Run configured checks
                        CI-->>GitHub: Report check results
                    end
                    QA->>GitHub: Review tests and decide whether to merge
                else Generation, validation, or publishing fails
                    Task->>Trello: Apply Test_Gen_Error and comment
                    Task->>DB: Record failure
                end
            end
        end
    end
```

The assistant does not execute or merge generated tests. Publishing can
succeed before a later Trello update fails, so inspect the card and GitHub PR
before retrying a failed or uncertain run. Retrieval and model errors can also
end the generation path early with `Test_Gen_Error`.
