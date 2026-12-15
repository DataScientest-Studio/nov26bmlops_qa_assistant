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
  only one of two cited sections is still expected to find both. Recall is a lower bound.

## Retrieval (spec chunks, lexical)

| Run | Mode | recall@1 | recall@3 | recall@5 | MRR | avg context chars (k=3) |
|---|---|---|---|---|---|---|
| Lexical retrieval | simulated | 0.839 | 0.952 | 0.968 | 0.938 | 2290 |
| Lexical retrieval | live | 0.839 | 0.935 | 0.984 | 0.938 | 2440 |
| Whole spec in prompt (baseline) | n/a | 1.000 | 1.000 | 1.000 | n/a | 7655 |

Retrieval sends about a third of the spec (k=3) at the cost of a few missed sections.

Missing at k=5: AC-101-5 (live and simulated), AC-101-4 (simulated only).

## Abstention

Retrieval alone does not refuse: TX-109..TX-111 still return passages (top scores
0.9 to 4.0 live). TX-999 returns none. A score threshold or the LLM stage must decide
`uncertain`. Status: pending.

## Pending

| Item | Status |
|---|---|
| LLM-backed review quality (with retrieval vs whole spec) | pending |
| Prometheus RAG metrics | pending |
| Recurring evaluation | pending |
| Citation feedback | pending |
| Hybrid (TEI embeddings) | pending |
| Final evaluation on `reference_cases.csv` | pending |
