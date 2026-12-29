# Evaluation sheet

Every result is labelled **simulated** (in-memory BM25 index, `make eval`) or
**live** (Meilisearch index filled by `make ingest`, `make eval-live`).
Numbers not measured yet are `pending`.

## Dev set

- 31 scored criteria (TX-101..TX-108): the query is the criterion text, the expected
  sections are the `spec_sections` of its ticket in `tickets.csv`. A cited section also
  covers its subsections.
- Abstention cases, reported apart: TX-109, TX-110, TX-111 (no reference) and TX-999
  (unknown ticket).
- `reference_cases.csv` is not used. It is reserved for the final evaluation.
- Limit: references are per ticket, not per criterion, so a criterion that belongs to
  only one of two cited sections is still expected to find both. Indirect references,
  such as TX-101's section 2 via section 5.1, are absent from the expected set; the
  scores do not measure retrieval of all relevant context.

## Ticket chunks in the index

`make ingest` indexes only tickets with status `done` (6 of the 11: TX-101 to TX-106), because
tickets in `ready_for_test` may still be reworked. No evaluation here searches ticket chunks:
retrieval and review quality use specification (and test) chunks only, so the results below do
not depend on this rule. Re-run (simulated, 2026-12-22): identical to the recorded values. If
past tickets are ever retrieved as references, that needs its own evaluation, excluding the
ticket under review from its own results; with 6 tickets it would be a very small sample.

## Retrieval (spec chunks, lexical)

| Run | Mode | recall@1 | recall@3 | recall@5 | MRR | avg context chars (k=3) |
|---|---|---|---|---|---|---|
| Lexical retrieval | simulated | 0.839 | 0.952 | 0.968 | 0.938 | 2290 |
| Lexical retrieval | live | 0.839 | 0.935 | 0.984 | 0.938 | 2440 |
| Whole spec in prompt (baseline) | n/a | 1.000 | 1.000 | 1.000 | n/a | 7655 |

The k=3 character count is per criterion over raw retrieval results, not the
actual LLM payload: the workflow selects, validates, truncates and deduplicates passages
across criteria. The whole-spec row is a theoretical retrieval baseline, not
an LLM quality measurement. Supplying the entire specification makes its
recall of labelled sections 1.000 by construction; it is not a retrieval-quality
comparison. With 10 spec chunks, k=5 returns half the corpus (about 3,800 of
7,655 characters), so recall@5 says little about retrieval concision or
relevance. Recall@1 and MRR are more informative about whether relevant
sections rank near the top.

Missing at k=5: AC-101-5 (live and simulated), AC-101-4 (simulated only).

## Hybrid TEI experiment (live)

The same live Meilisearch specification index and 31 scored dev criteria were
used for both methods. Hybrid combines the lexical top five with the cosine
top five from local TEI (`BAAI/bge-small-en-v1.5`, 384 dimensions), using
equal-weight reciprocal rank fusion with k=60. Inputs are truncated to TEI's
token limit; no embeddings are written to the index and no LLM is called.

| Method | recall@1 | recall@3 | recall@5 | MRR | avg context chars@3 | total seconds |
|---|---:|---:|---:|---:|---:|---:|
| Lexical | 0.839 | 0.935 | 0.984 | 0.938 | 2440 | 0.08 |
| Hybrid RRF | 0.806 | 0.968 | 1.000 | 0.935 | 2367 | 1.79 |

These are single local runs, not a latency benchmark. Hybrid did not demonstrate
an overall ranking gain: recall@1 and MRR are slightly lower, while the
recall@3 and recall@5 increases each amount to one additional criterion in this
31-criterion dev set. Keep this as an experiment, not evidence to adopt hybrid
retrieval as the default. Hybrid time includes the
cold-start embedding of 10 spec chunks, plus the 35 scored and no-reference
queries; subsequent queries reuse the document cache. At k=5, AC-101-5 misses
one expected section lexically but not with hybrid. The ticket-level label and
indirect-reference limitations above apply to both methods, and no LLM review
quality was measured.

Dense retrieval also returned passages for the synthetic TX-999 no-reference
query, for which lexical returned none. In the actual workflow TX-999 is blocked
as an unknown ticket before retrieval. The three real no-reference tickets
returned passages with both methods; abstention was measured for lexical retrieval only (see Abstention).
Use `make eval-hybrid EVAL_HYBRID_ARGS=--json` for per-case results.

## Abstention

Raw retrieval does not refuse: TX-109..TX-111 still return passages (top scores
0.9 to 4.0 live). TX-999 returns none. The review workflow skips specification
retrieval for tickets with no named sections, so those raw matches are not sent
to the model.

Measured on 2026-12-17 (`make eval-live` and `make eval`): could one minimum score on
the top passage separate a query the spec can answer from one it cannot? The answerable
side is the 31 scored criteria. The unanswerable side is 20 queries written for this
check (`OUT_OF_SCOPE_QUERIES` in `evaluation/retrieval.py`): 6 on subjects the spec does
not mention at all and 14 that reuse its vocabulary (fare, trip, taxi, passenger,
surcharge, API) for features it does not describe.

| Index | Lowest top score, 31 answerable | Highest top score, 20 out of scope | Answerable criteria at or below the best out-of-scope query |
|---|---|---|---|
| Live (Meilisearch) | 3.474 | 5.130 | 6 of 31 |
| Simulated (in memory) | 4.362 | 5.770 | 5 of 31 |

No score threshold separates them. With only the 6 unrelated queries the live scores did
separate (1.992 against 3.474), which would have suggested a threshold works; the 14
queries that share the spec's words overturned that. So abstention is not implemented as a
retrieval score cutoff. It stays with the workflow (no passages for tickets that name no
section, `blocked` for unknown tickets) and with the model, which can answer `uncertain` or
raise a question. The 20 queries are my own, not labelled by a second person, and 20 is a
small sample; the result says a simple cutoff is unreliable here, not that none could
work. Relevance of the passages returned for answerable criteria is covered by recall and
MRR above.

## Exploratory LLM review: TX-101

On 2026-12-15, Qwen3-14B-MLX was called through the local model server with
tracing disabled, using the same ticket and review agent. This was an
exploratory run, not a scored benchmark or an end-to-end LiteLLM/API test.

| Context | Observation |
|---|---|
| Live retrieval and the then-active workflow filter | Sections 5.1 and 5.2 reached the model; 5.1 was truncated. The model returned indices outside the two-passage list, so validation blocked the review. |
| Full specification | All 7,655 characters were supplied as one passage. The model again returned invalid indices, so validation failed. |

The retrieved-context response identified missing section 2, which the previous filter
excluded, but also reported a contradiction about an empty body that section
5.1 explicitly says is valid. The full-spec response likewise contained
questionable findings. The two context formats also differed in passage count,
so this pilot does not establish which approach is more accurate. A comparison
needs a curated dev set, human-labelled expected findings, valid citations and
consistent passage formatting; the held-out reference set remains reserved.

The repeatable `make eval-review` command reran TX-101 with the same local
model and live retrieval. Retrieved context used 1,534 characters, 918 input
tokens and 544 output tokens (35.26 s); full spec used 7,655 characters,
2,673 input tokens and 549 output tokens (32.49 s). Both responses again failed
citation validation. These are single-run observations, not quality scores or
a reliable latency comparison. The configured default model (`groq-gpt-oss`)
has not been evaluated; the model-assisted review experiments below use Qwen.

After removing the section-name filter, a live Meilisearch context capture for
TX-101 included sections 5.1, 5.2, 2, 4 and 5.4. Section 2 reached the
assessor input; sections 4 and 5.4 may be unrelated to the ticket. This check
did not call an LLM or assess relevance.

### Qwen3.5-4B Q4_K_M in Docker

On 2026-12-16, the CPU-only llama.cpp server ran one TX-101 comparison
directly, with hybrid retrieval and tracing disabled. The Mac used an M2 Pro;
Docker had approximately 8 GiB of memory. Thinking was disabled and the
context limit was 8,192 tokens. This is exploratory, not a scored benchmark.

| Context | Characters | Input / output tokens | Time | Citation validation |
|---|---:|---:|---:|---|
| Retrieved, six passages | 4,094 | 1,738 / 320 | 32.19 s | indices in range |
| Whole spec, one passage | 7,655 | 2,676 / 2,612 | 164.37 s | invalid indices |

The retrieved response referred to section 5.1 but selected indices for
sections 2 and 5.3, so passing the index-range check did not establish that
the evidence supports the finding. The whole-spec response contained
out-of-range indices and repetitive findings. Human review is needed; these
two different context formats are not a controlled quality comparison.
The evaluation exits nonzero when citations fail validation. A separate
synthetic structured-output request through LiteLLM succeeded.

## Model review quality on labelled criteria (live, Groq)

Measured on 2026-12-17 with `make eval-review-quality`. Every one of the 34 catalogue
criteria has a label in `docs/data/review_dev_set/criterion_labels.csv`: `ambiguous`
(TX-109, TX-110, TX-111, which name no specification section) or `clear` (the other 31,
settled by the section the ticket cites). The labels come from the tickets and
`FUNCTIONAL_SPEC.md` only; they are used for scoring and never sent to a model.
`reference_cases.csv` is not used. The labels are single-reviewer labels and a second
team member has not confirmed them.

The model is called directly through Groq (`reasoning_effort` low, temperature 0), so the
LiteLLM cache, fallback and prompt-injection check were not in the path. Two contexts per
ticket: **retrieved** (the passages the workflow attaches, at most 800 characters each) and
**whole spec** (all ten sections in full, one passage each, no retrieval). The prompt was
not changed.

| Measure | gpt-oss-20b (default), retrieved, 3 runs | gpt-oss-120b, retrieved, 2 runs | gpt-oss-120b, whole spec, 1 run |
|---|---|---|---|
| calls that passed validation | 23/33 | 22/22 | 11/11 |
| ambiguous criteria flagged | 9/9 | 6/6 | 3/3 |
| clear criteria flagged | 55/57 (0.965) | 60/62 (0.968) | 31/31 (1.000) |
| findings per valid call | 5.87 | 6.05 | 7.45 |
| contradiction findings (none labelled) | 24 in 23 calls | 11 in 22 calls | 11 in 11 calls |
| findings citing a section of the ticket | 0.878 | 0.735 | n/a |
| avg seconds per call | 17.4 | 14.1 | 23.6 |
| avg tokens in / out | 1049 / 583 | 1396 / 925 | 2808 / 1032 |

Reading of the table:

- **Ambiguity recall is not informative.** Every ambiguous criterion was flagged in every
  valid call, but so were 96.5% to 100% of the clear criteria. The review does not separate
  criteria that need a clarification from criteria that do not.
- **Manual classification of one run.** For the 46 findings of gpt-oss-20b in run 1
  (retrieved, valid calls), a finding was labelled *useful* if it points at a gap that
  neither the criterion nor the specification fills, *answered* if the criterion or the
  specification states the answer, and *out of scope* if it concerns another ticket or is
  generic. Result: 6 useful (13%), 26 answered (57%), 14 out of scope (30%). Of the
  6 useful findings, 3 are the expected questions on TX-109, TX-110 and TX-111 (missing
  target and percentile, threshold for a significant change, metric and target). Among
  the 40 findings on TX-101 to TX-106 only 3 were useful.
- **Contradictions.** None of the 17 contradiction findings of gpt-oss-120b in run 1
  (both contexts) is a contradiction between a ticket and the specification; each asks a
  question the specification answers. No contradiction is labelled in the dev set.
- **Retrieved context against all sections (gpt-oss-120b).** Retrieved context used about
  half the input tokens (1396 against 2808), was faster per call (14.1 s against 23.6 s),
  and produced fewer findings (6.05 against 7.45) and fewer contradiction findings per call
  (0.5 against 1.0). The clear-criteria flag rate was about the same. Quality of the
  findings was not classified for the whole-spec runs, so this does not show that either
  context gives better findings, only that retrieval costs less and is not worse on these
  measures.
- **Reliability of the default model.** gpt-oss-20b produced a valid result in 23 of 33
  calls. Six failures were HTTP 400 responses from the provider, and they were the same two
  tickets in all three runs (TX-105 and TX-108); gpt-oss-120b answered both. Four were
  citations that did not validate and one a contradiction without specification evidence.
  Whether the proxy fallback to gpt-oss-120b covers a 400 response was not tested. A first
  attempt only is counted; the workflow retries once.

Limits: three runs of one model and one run of the second, a single reviewer, a small
corpus (11 tickets), and a prompt that was not tuned. Seconds are single local runs, not a
latency benchmark. The first version of this evaluation sent the whole specification as one
passage; the model then cited indices that did not exist (0 of 11 valid calls with
gpt-oss-120b), so that variant measured the citation format, not review quality, and its
results are discarded. The run with gpt-oss-20b used most of its daily token allowance.

Next step this evidence supports: change the review prompt so that a finding is only raised
when neither the criterion nor the supplied passages answer the question, as a new prompt
version, and rerun this command to compare the flag rate on clear criteria and the useful
share on the same labels.

## Code retrieval for test generation (lexical)

Measured on 2026-12-29 with `make eval-code` (simulated) and `make eval-code-live`. The labels
in `docs/data/retrieval_dev_set/code_labels.csv` name, for the 31 scored criteria, the source
symbols a tester has to read, and for 5 of them an existing test. The query is the criterion id
and text only; test generation also searches with the pull request and reads the changed files.

| Group | Run | recall@1 | recall@3 | recall@5 | MRR |
|---|---|---|---|---|---|
| source (31 criteria) | simulated | 0.559 | 0.801 | 0.892 | 0.762 |
| source (31 criteria) | live | 0.468 | 0.801 | 0.876 | 0.703 |
| existing tests (5 criteria) | live | 0.800 | 0.800 | 1.000 | 0.840 |

Retrieval of code is weaker than retrieval of the specification (live recall@3 0.935).
`RequestData`, the input contract of the API, is not found within 5 results for AC-101-2,
AC-101-4 and AC-101-5. Nothing was tuned on these numbers. The labels are by one person, and
five test criteria are too few to say anything about test retrieval.

## Ticket review prompt versions (live, gpt-oss-20b)

Measured on 2026-12-29 with `make eval-review-quality`, one run per version, retrieved context,
the same 34 labelled criteria, called directly through Groq.

| Measure | v1 | v2 | v3 (default) |
|---|---|---|---|
| valid calls | 10/11 | 11/11 | 11/11 |
| ambiguous criteria flagged | 3/3 | 1/3 | 3/3 |
| clear criteria flagged | 27/27 | 9/31 | 17/31 |
| findings per valid call | 5.20 | 1.55 | 3.09 |
| contradiction findings (none labelled) | 9 | 1 | 1 |

v3 keeps every ambiguous criterion and flags far fewer clear ones than v1, so it stays the
default. It still flags more than half of the clear criteria. v2 is quieter but misses two of
the three ambiguous ones. One run of one model; the findings were not classified by hand.

## Manual case drafts that pass validation

On 2026-12-29 the model (through LiteLLM) drafted cases for TX-101 to TX-108 once. The same
recorded answers were then scored with the old and the new validation rule.

| Rule | Cases accepted | Criteria with a case |
|---|---|---|
| Basis must quote the criterion line | 8 of 23 | 7 of 31 |
| Criterion line is added when the basis quotes only the specification | 16 of 23 | 13 of 31 |

Every basis line still has to be copied from the criterion or the specification; most of the
remaining rejections quote part of a specification line. Acceptance says nothing about whether
a case is good, and the model often drafts fewer cases than there are criteria.

## Test generation from approved cases (TX-107, live, dry run)

Command: `python -m backend.api.assistant_api.evaluation.test_generation --ticket TX-107
--pull-url <PR #18> --out <dir>` (PR #18 head `118519c`). Steps 2 and 3 run with the real
model, every drafted case that passes validation is approved automatically, and nothing
is published. Generated files were read, then run on a checkout of the PR head.

Each row is a single run, not an average. The gateway caches identical requests, so a
rerun with unchanged requests repeats the recorded answers. A run takes about 6 to 11
minutes because of the provider rate limits.

| Run | Model | Tests written | Result on PR #18 | Why the rest is missing or fails |
| --- | --- | --- | --- | --- |
| First, only AC-107-1 had approved cases | gpt-oss-20b | 2 | 2 passed | AC-107-2 and AC-107-3 had no approved case |
| Several runs before the fixes below | gpt-oss-20b | 0 | not run | Refused imports (`os`, `requests`, `sqlalchemy`), bare module names listed as imports; one GitHub read timeout |
| After the import, network and `sqlalchemy` changes | gpt-oss-20b | 2 | 2 passed | AC-107-2: bare module names listed as imports |
| Same recorded answers, after accepting bare module names | gpt-oss-20b | 3 | 2 passed, 1 failed | AC-107-2 test never fakes the download and reads a second, empty database |
| Prompt asks for offline tests and one database file | gpt-oss-20b | 0 | not run | Correctly refused: one test used `os.environ`, the other `monkeypatch.getenv`, which pytest does not have |
| Same prompt, larger model | gpt-oss-120b | 4 | 2 passed, 2 failed | AC-107-2 and the extra test: expect a quarantine table although no row is quarantined, compare the stored hash with a URL, patch a reader the code does not use |

Findings:

- AC-107-1 (input validation, no state) gives correct tests. AC-107-2 (idempotent
  ingestion: download and database) has not produced a correct test with either model.
- Every failure read so far is a defect in the generated test, not in the application.
  Both AC-107-2 tests that ran also downloaded the real data set, so the prompt's offline
  rule is not enforced; blocking network access during the run would enforce it.
- Human review of the generated pull request stays necessary.
- Not changed: refused code is not sent back to the model for a correction (refused
  imports are). Whether it should be is a team decision.

Changes made from these runs: `sqlalchemy` and `sqlite3` are allowed; `requests` and
`httpx` may be imported only to replace them or raise their exceptions; a bare module
name in the import list is read as an import statement and passes the same filter; a
refused criterion no longer discards the other criteria; the request lists the allowed
imports.

## Completed

| Item | Status |
|---|---|
| Prometheus RAG metrics | implemented: per-search counts, outcomes, latency and returned passages, before workflow selection and validation |
| Citation feedback | implemented: authenticated helpful/not helpful votes per model-selected evidence passage, persisted per user and review. `make feedback-report` groups the votes that still match their review by spec section and lists passages voted down; a person decides what to change. The local database holds no votes yet, so the report has only been run on test data, not on real reviewer opinions. |
| Retrieval quality threshold | `make eval-live` fails (status 3) below recall@3 0.90, recall@5 0.95 or MRR 0.90; the minimums sit just under the measured 0.935, 0.984 and 0.938. The workflow step propagates the failure; checked locally by forcing a miss. |
| Abstention by retrieval score | measured: no score threshold separates answerable from out-of-scope queries (see Abstention), so none is applied |
| Hybrid (TEI embeddings) | exploratory live retrieval experiment completed; optional workflow mode |
| Model review quality on labelled criteria | measured for gpt-oss-20b and gpt-oss-120b on 34 labelled criteria (`make eval-review-quality`); flags almost every criterion, labels need a second reviewer |

## Configured

| Item | Status |
|---|---|
| Recurring retrieval evaluation | workflow configured for pull requests, weekly and manual live retrieval runs, now with the quality minimums above. Neither a scheduled run nor the workflow itself has run on GitHub with these changes; only the command and the pipe logic were checked locally. |

## Pending

| Item | Status |
|---|---|
| Useful-finding rate for the whole-spec context and for gpt-oss-120b | pending: manual classification covers one run of gpt-oss-20b only |
| Second reviewer for the criterion labels and the manual classification | pending |
| Final evaluation on `reference_cases.csv` | pending |
