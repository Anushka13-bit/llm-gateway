# Changelog

What each version added and what was measured. Newest first.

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
