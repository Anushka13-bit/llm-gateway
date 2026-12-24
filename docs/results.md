# Results

What was measured, what was not, what broke and what to improve. Commands and conditions are in [CHANGELOG.md](../CHANGELOG.md).

## Goals

| Goal | Target | Result |
|---|---|---|
| G1 One endpoint | 2 hosted + 1 local | Local tested live. Claude and Gemini are built and tested against fake replies only |
| G2 Lower cost | 30% cheaper, under 3% quality loss | **Not measured.** Needs provider keys |
| G3 Low overhead | under 50 ms p95 on a cache miss | Cache off: met (29 ms). Cache on: **not reliably met** (45 to 73 ms) |
| G4 Every request traceable | all fields | Met |
| G5 Eval harness | cost, latency, quality table | Built. Only run with fake models |
| G6 Fewer re-prompts | 30% fewer attempts | **Not measured.** The simulation has only run with scripted models |

## Load test

`uv run python -m scripts.load`, on an 8-core laptop shared with the load generator, the databases and other apps. The fake provider answers in 50 ms, and embeddings are fake too.

| Run | Rate reached | Added delay p50 / p95 (traces) | Added delay p95 (clients) | Most requests per second |
|---|---|---|---|---|
| 20 users, cache on, run 1 | 98/s | 26 / 48 ms | 44 ms | 279 |
| 20 users, cache on, run 2 | 99/s | 31 / 73 ms | 75 ms | 262 |
| 20 users, cache on, run 3 | 99/s | 30 / 45 ms | 50 ms | 180 |
| 20 users, cache off | 99/s | 17 / 29 ms | 36 ms | 305 |
| 50 users, cache on, run 1 | 153/s | 43 / 392 ms | 793 ms | 107 |
| 50 users, cache on, run 2 | 199/s | 57 / 96 ms | 75 ms | 212 |
| 50 users, cache off | 184/s | 17 / 141 ms | 365 ms | 330 |

- The spread between equal runs is large, so treat these as rough. The machine was short of memory.
- The cache lookup is the slowest step the gateway adds: an embedding call, then a database search.
- **Real embeddings are slower:** `nomic-embed-text` on this laptop took 137 ms at p95 with 8 requests at once.
- Streaming and the speed of two gateways together were not load tested.

## Two gateways

Checked on the Compose stack, started from a fresh clone:

- 80 parallel requests against a $0.10 budget, each able to cost about $0.02: 20 passed, 60 were refused, and spending stayed under the budget.
- With one gateway stopped, all 6 following requests succeeded.

## What broke, and what it taught

- **The cache would have switched itself off as it grew.** Postgres parsed the embedding again for every row, so a lookup took 610 ms with 5,000 entries. Small test tables hid it. Now 9 ms.
- **5+3 and 5-3 shared an answer.** Embeddings barely see symbols. A hit now also needs matching facts.
- **One bad request could pause a provider for everyone.** A malformed `response_format` crashed the adapter, which counted as a provider failure.
- **Fast users erased their own results.** Whether a retry helped was saved in the background, sometimes before the row it belonged to existed.
- **A judge from the same family as a backup model** would have blocked every real evaluation. Only the merge of two features showed it.

## Security: known gaps

- Grafana connects as the database owner, so anyone who can write queries there can change data. Give it a read-only role before sharing it.
- Wrong API keys are not limited per IP address, and each one costs a database query.
- `/v1/models` has no rate limit.
- The balancer in the stack has no TLS. It is for demos.
- Dependencies have not been audited for known vulnerabilities.

## What to improve next

1. Measure cost and quality with real providers, then decide whether to turn the cascade on.
2. Label 50 answers by hand to check the judge.
3. Make the cache lookup faster: a quicker embedding service first.
4. Run the load test on a quiet machine, with the load generator on another one.
