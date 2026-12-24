# Changelog

What each version added and what was measured. Newest first.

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
