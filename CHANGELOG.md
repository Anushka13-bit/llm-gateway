# Changelog

What each version added and what was measured. Newest first.

## v1.0 Hardening (code done, not released)

- **One command** starts the whole product with a fake provider: `docker compose -f compose.stack.yaml up --build -d --wait`. Two gateways, balancer, databases, Grafana. Passwords are generated on the first start.
- **Load test:** `python -m scripts.load`. Results and conditions are in [docs/results.md](docs/results.md).
- **Faster:** connections to providers are kept in small pools, and a needless database round trip per query is gone. The gain is measured in isolation, not end to end.
- **Security fixes:** one tenant could pause a provider for everyone with a malformed `response_format`; a small JSON schema could hang the gateway; requests had no size limit (now 1 MB); text with NUL characters went unlogged; large schemas were missing from the budget reservation, also for retries and the cascade.
- `DELETE /admin/keys/{key_id}` revokes a key at once.
- **Lost outcomes:** a quick next message could erase the record of whether a retry helped.

Known gaps are listed in [docs/results.md](docs/results.md).

## Gemini provider

- Gemini is the second hosted provider, behind Claude in every tier. Set `GEMINI_API_KEY` to switch it on. With only that key, it serves all tiers on its own.
- Hidden thinking tokens are billed even if the provider counts them only in its total.
- A bad key that is reported as error 400, as Gemini does, now falls back to the next provider.

Current Gemini models ignore `temperature`. **Not checked:** a live call, because no key is configured.

## v0.9 Cascade and recovery

- **Re-prompt recovery:** when a user asks the same thing again, the gateway stops repeating the answer that failed. It evicts the cached answer, then tries a stronger model, then a rewritten prompt, then (if enabled) one clarifying question.
- Needs `X-Session-Id`, `X-User-Id` or `user` from the client. Redis keeps hashes and embeddings for 10 minutes, never the text.
- Each conversation has a cap on interventions and on extra cost.
- `POST /v1/feedback` rates an answer. `GET /admin/frustration` and three dashboard panels show how often users ask again and whether the help worked.
- **Cascade:** `auto` can answer with the cheap tier and pay for the strong one only if the answer is empty, invalid or unsure. Off by default, because its effect on quality is not measured.

Detection, from `python -m evals.recovery.tune` with nomic-embed-text at 0.73, on pairs drafted by the author of the rules and not yet reviewed:

| Pairs | Precision | Re-asks found | False interventions |
|---|---|---|---|
| 120, used in the design | 94.1% | 96.0% | 4.3% |
| 80, not used in the design | 95.8% | 67.6% | 2.2% |

Without embeddings, only exact repeats and complaints are noticed, and the second row drops to 17.6% found. A reworded question asked more than a minute later only skips the cache. It does not move to a stronger model.

**Not shown:** that recovery helps users. The benchmark (`python -m evals.recovery.simulate`) has only run against scripted mock models.

Known limits: rewriting works only if the client sends the earlier messages. While Redis is down, a user who asks again can get the same cached answer.

## v0.8 Eval harness

- **One command compares setups:** `python -m evals.compare --run first --cap 2.00 --judge judge` sends 292 labelled prompts through always-large, always-small (with and without the local model) and cache-only. It prints cost, speed, checks passed, judge score and wrong cache hits.
- **Spend cap:** it covers all setups and the judge. Requests in flight are counted. The same command resumes a stopped run.
- **Scoring:** 212 prompts have a checkable answer. The other 80 are scored by a judge from another maker (Gemini). Side-by-side judging asks in both orders, and a judge that changes its mind counts as a tie.
- **Judge check:** `python -m evals.agreement` compares the judge with 50 answers labelled by a person.
- **Request explorer:** `/admin/explorer` lists requests and shows each trace. It asks for the admin token.

**Not measured yet:** quality, savings, judge agreement and the real rate of wrong cache hits. They need provider keys and the 50 human labels. So far the pipeline has only run against mock models.

Results are files in `evals/results/`, not database tables. Replaying stored prompts is not built, but `--workload` takes any file in the same format.

## Fixes after v0.7

- **Wrong cache hits:** symbols and repeated numbers must now match, so `5+3` and `5-3`, or C++ and C#, no longer share an answer. "Isn’t" with a curly apostrophe counts as "not".
- **Opt-out:** `cache_answers: false` in `PUT /admin/storage/{tenant_id}` stops caching for a tenant and deletes its saved answers.
- **Duplicates:** the same question asked many times at once is stored once.
- Questions such as "What day is it?" are never cached.
- **Slow lookups:** after a few calls Postgres parsed the embedding again for every entry. With 5,000 entries and realistic vectors the query took 610 ms, over the 500 ms limit, so the cache would have stopped working. It now takes 9 ms (medians, on a busy laptop).

The accuracy table below still holds: the stricter check gives the same result on all 300 labelled pairs.

## v0.7 Semantic cache

- A question asked again in other words is answered from an earlier answer, at no cost. `X-Gateway-Cache` says `hit`, `miss` or `skip`.
- Entries are kept apart by tenant, model tier, system prompt, output format and token limit.
- Similarity alone was not safe ("Celsius to Fahrenheit" and the reverse score 0.99), so numbers, opposite words and word order must agree too.
- Skipped for conversations, high temperature, time-sensitive or long prompts, redacted or suspicious prompts, and `X-Cache: bypass`.
- Truncated, empty, failed or invalid answers are never stored. Prompts are not stored, only their vectors.
- If embeddings are slow or unavailable, the request carries on as a miss.
- Needs `ollama pull nomic-embed-text` (274 MB), or any provider with an `/embeddings` endpoint.

Threshold from `python -m evals.cache.tune`, with nomic-embed-text at 0.94:

| Question pairs | Served answers that were right | Rewordings that were served |
|---|---|---|
| 200, used in the design | 100% | 36% |
| 100, not used in the design | 100% | 38% |

Only 44 pairs were served in total, so this does not prove precision above 98% on real traffic. v0.8 measures false hits again.

Lookup time with `python -m scripts.cache_latency` and mock vectors: p95 12 ms with 5,000 entries in one scope, 36 ms with 10,000. The real embedding took 23 ms at p95, one request at a time, and 137 ms with 8 at once.
**Not checked:** both parts together under load with the real embedding model.

## v0.6 Guardrails

- Cards, Aadhaar numbers, phone numbers and emails are replaced before a prompt reaches a provider. Checksums keep order numbers intact.
- Likely prompt injections are flagged in `X-Gateway-Flags`, or blocked if configured.
- Non-streaming answers never contain gateway keys. JSON answers are checked against the client's schema.
- Prompts are not stored unless a tenant turns it on (`redacted` or `full`). Stored prompts expire.

Measured with `python -m evals.guardrails.score`:

| Check | Caught | False alarms on 100 normal prompts |
|---|---|---|
| Personal data (71 prompts) | 95.8% | 1% |
| Prompt injection (40 attacks) | 70% | 0% |

The prompts were written by the same author as the rules, so expect lower scores on real traffic. Reworded, translated and encoded attacks get through: treat injection detection as a signal, not a defence.

Known limits: system prompts are not redacted, and streamed answers are checked but not changed.

## v0.5 Resilience and routing

- Retries with growing, jittered delays, then fallback to the next backend. Bad requests are never retried.
- Circuit breaker per provider. Every probe outcome is handled, so a provider cannot stay blocked by accident.
- Streaming can fall back until the first text is sent.
- One deadline covers all attempts; after it the client gets a 504.
- `auto` picks a tier from tenant policy, keywords and prompt length, and the trace says why.

Measured with `python -m scripts.chaos <error rate> 500` (one failing provider, one healthy, half the requests streaming):

| Provider error rate | Requests that succeeded | Calls to the failing provider |
|---|---|---|
| 30% | 100% | 638 |
| 100% | 100% | 20 (the breaker stopped the rest) |

## v0.4 Limits and budgets

- Requests and tokens per minute for each key: token buckets in Redis, checked and updated in one Lua script.
- Daily and monthly budgets per tenant. The worst case is reserved before the call and settled to the real cost after it, on every exit path.
- One warning in the log when a tenant reaches 80% of a budget.
- If Redis is down, rate limits let requests through and budgets reject them with a 503.
- Admin endpoints to create keys and set budgets.

Measured: 100 parallel requests against a limit of 10 let 10 to 12 through. 40 parallel requests never took a tenant over budget. Redis spend equals the Postgres total exactly.

## v0.3 Tracing and cost

- Every request has a trace: one span per stage, with timing and the decision taken.
- Exact cost from configured prices, using `Decimal`. If a stream is cut before usage is reported, the cost is estimated and marked.
- Headers: `X-Trace-Id`, `X-Gateway-Model`, and `X-Gateway-Cost-USD` on non-streaming replies.
- Admin endpoints for requests and traces.
- Grafana at http://localhost:3000: spend, latency percentiles, errors, overhead. A test runs every panel's SQL.

Known limit: if a client leaves while Claude is still thinking, the hidden thinking tokens are not in the estimate.
**Not checked:** logged tokens against a hosted provider's own usage report.

## v0.2 Providers and auth

- API keys per tenant, stored only as hashes. Keys can be limited to certain models.
- Claude adapter for API version 2026-10-21, next to the OpenAI-compatible one.
- Providers without a key in the environment are switched off at startup.
- OpenAI-shaped errors and `GET /v1/models`.
- One `requests` row for every authenticated call: success, rejection, failure or disconnect.

Requests with a bad key are answered with 401 and not stored, so strangers cannot fill the database.

Checked: tests over real HTTP with real Postgres. The Claude adapter is tested against response shapes from the Claude docs.
**Not checked:** a live call to a hosted provider, because no API key is configured. The second hosted provider is not chosen yet.

## v0.1 Streaming proxy

- OpenAI-compatible `POST /v1/chat/completions`, normal and streaming.
- Startup fails on invalid config or a weak admin token.
- Mock provider with adjustable latency, errors, token counts and scripted replies.
- Upstream failures before the first chunk return a real error status. Later ones are reported inside the stream.
- Unsupported fields such as `tools` return a 400 that names the field.

Checked: 18 tests, and the OpenAI SDK against a local Llama 3.2 model through Ollama in both modes.
