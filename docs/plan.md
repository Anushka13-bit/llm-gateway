# Development Plan

Ten versions. Each is a GitHub milestone, ends in something you can demo, and is tagged as a release. Requirement IDs refer to [project-spec.md](../project-spec.md).

| Version | Name | Demo at the end | Guide phase |
|---|---|---|---|
| v0.1 | Streaming proxy | OpenAI SDK streams through the gateway to the mock | 0, 1 |
| v0.2 | Providers and auth | Same client code, three real backends, keys required | 2 |
| v0.3 | Tracing and cost | Open one request and see its stages and cost; first dashboard | 3, part of 9 |
| v0.4 | Limits and budgets | Budget runs out under parallel load and cuts off correctly | 4 |
| v0.5 | Resilience and routing | Kill a provider; traffic keeps flowing | 5 |
| v0.6 | Guardrails | Personal data never reaches the provider or the database | 7 |
| v0.7 | Semantic cache | A paraphrase is answered from cache, with a measured threshold | 6 |
| v0.8 | Eval harness | Results table for large, small and cached setups | 10 |
| v0.9 | Cascade and recovery | A re-asked question escalates; attempts drop | 8 |
| v1.0 | Hardening and launch | Load test numbers, README, video | 11, 12 |

The Guide estimates 12 weeks for all phases at 10 to 15 hours a week.

**Checkpoints**
- After v0.5 it is a credible gateway: usable, observable and resilient.
- After v0.8 it has the core portfolio numbers. If time is short, go from here to v1.0.
- v0.9 is what sets it apart.

## How an issue is written

```
Title: feat(limits): atomic token bucket per API key
Why: one sentence, with the requirement ID (LIM-1)
Scope: what is included, and what is not
Acceptance: checks that can be run
Labels: type, priority, area      Milestone: v0.4
```

Each bullet under "Issues" below is one GitHub issue, in the order listed. Closely coupled issues share a PR.

---

## v0.1 Streaming proxy

**Issues**
1. `chore(infra)`: repo skeleton, pinned dependencies, `.env.example`, `.gitignore`, issue and PR templates
2. `chore(infra)`: Docker Compose with Postgres + pgvector and Redis; migration runner
3. `chore(infra)`: GitHub Actions running lint and tests on every PR
4. `feat(api)`: config loader that fails at startup on invalid config or a default admin token
5. `feat(providers)`: mock provider with latency, error rate and token counts (PRV-4)
6. `feat(api)`: `/health` and chat completions proxy, normal and streaming (API-1, API-2)

**Done when**
- [x] The OpenAI SDK works against the gateway in both modes
- [x] Disconnecting mid-stream stops the mock provider
- [x] If the upstream fails before the first chunk, the client gets an error status, not a 200
- [x] CI is green, and CLAUDE.md has working commands

## v0.2 Providers and auth

**Issues**
1. `feat(auth)`: core migration, hashed API keys, key creation script (AUTH-1)
2. `feat(providers)`: adapter interface, normalised types, OpenAI-compatible adapter (PRV-1, PRV-2)
3. `feat(providers)`: Anthropic adapter: system prompt, thinking-aware `max_tokens`, no sampling parameters, typed stream events
4. `feat(providers)`: Ollama and second hosted provider through config; model aliases (RTE-1)
5. `feat(api)`: request validation, OpenAI-shaped errors, `/v1/models` (API-3, API-5)
6. `feat(tracing)`: one `requests` row per call, written in the background and flushed at shutdown (TRC-2)
7. `feat(auth)`: allowed models per key (AUTH-2)

**Done when**
- [ ] Two hosted backends and Ollama answer through one endpoint, both modes
- [x] Missing, wrong and revoked keys return 401; a disallowed model returns 403
- [x] `tools` or image content returns a clear 400
- [x] Success, failure and cancellation each leave exactly one row

## v0.3 Tracing and cost

**Issues**
1. `feat(tracing)`: spans table and nested per-request tracer (TRC-1)
2. `feat(tracing)`: `Decimal` cost from the price table; estimated usage for cancelled streams (PRV-3)
3. `feat(api)`: trace, model and cost headers (API-4)
4. `feat(api)`: `GET /admin/traces/{id}` and `GET /admin/requests`
5. `feat(dashboard)`: Grafana with spend, latency percentiles and errors (DSH-1, DSH-2)

**Done when**
- [x] Computed cost matches a hand calculation and the response header
- [ ] Logged tokens match each provider's own usage report
- [x] Dashboard loads from a fresh `docker compose up`

## v0.4 Limits and budgets

**Issues**
1. `feat(limits)`: token bucket Lua script, 429 with `Retry-After` (LIM-1)
2. `feat(limits)`: atomic budget reserve, settle and release (LIM-2)
3. `feat(limits)`: failure policy when Redis is down
4. `feat(api)`: `POST /admin/keys` and `PUT /admin/budgets/{tenant_id}`
5. `feat(limits)`: tokens per minute (LIM-3)
6. `feat(limits)`: alert at 80% of budget (LIM-4)

**Done when**
- [x] 100 parallel requests against a limit of 10 let through about 10
- [x] Parallel requests cannot push a tenant over budget
- [x] Provider errors and cancelled streams leave no reservation behind
- [x] Redis spend equals the Postgres total within rounding
- [x] Rejected requests appear in `requests` with a trace
- [x] With Redis stopped, budgets reject with 503

## v0.5 Resilience and routing

**Issues**
1. `feat(routing)`: retry with backoff and jitter, retryable errors only (RTE-2)
2. `feat(routing)`: circuit breaker that always releases its probe (RTE-3)
3. `feat(routing)`: fallback for normal and streaming calls; total deadline
4. `feat(limits)`: reserve at the priciest backend in the chain
5. `feat(routing)`: rule-based `auto` alias, decision recorded in the trace (RTE-4)
6. `test(routing)`: chaos script with one provider failing 30% of the time

**Done when**
- [x] Chaos run succeeds at least 99% of the time (PRD headline: 99.5%)
- [x] Breaker opens, probes and recovers, including when the probe gets a 400 or is cancelled
- [x] A 400 is neither retried nor counted against the breaker
- [x] With every backend dead, the client gets 502 or 503 within the deadline

## v0.6 Guardrails

**Issues**
1. `feat(guardrails)`: PII redaction with digit boundaries, cards first (GRD-1)
2. `feat(guardrails)`: injection heuristics with flag, block and off (GRD-2)
3. `feat(guardrails)`: JSON output validation and output redaction (GRD-3)
4. `feat(tracing)`: opt-in prompt storage and retention cleanup (TRC-3)
5. `test(guardrails)`: labelled sets (about 60 PII, 40 attacks, 100 benign) and scoring script

**Done when**
- [x] Spaced and unspaced cards, phones and Aadhaar numbers are redacted; order numbers are untouched
- [x] A search of Postgres after the test run finds no planted personal data
- [x] Precision, recall, detection and false-positive rates are recorded, even if low

## v0.7 Semantic cache

**Issues**
1. `feat(cache)`: local embeddings off the event loop, model included in the image
2. `feat(cache)`: scoped lookup and store with TTL and bypass header (CCH-1, CCH-2, CCH-3)
3. `feat(cache)`: skip rules (CCH-4)
4. `feat(cache)`: replay hits as a stream; hourly cleanup
5. `test(cache)`: about 200 labelled pairs and threshold tuning (CCH-5)
6. `feat(dashboard)`: hit-rate panel (DSH-3)

**Done when**
- [x] Threshold comes from the precision table (at least 0.98 precision)
- [x] Another tenant, system prompt, alias or output format never hits
- [x] Truncated or failed answers are never stored
- [ ] p95 lookup time is measured and fits the 50 ms budget

## v0.8 Eval harness

**Issues**
1. `test(evals)`: 200 to 500 prompt workload with category labels
2. `feat(evals)`: runner with a spend cap and saved results (EVL-1)
3. `feat(evals)`: validators and rubric judge from another model family (EVL-2)
4. `feat(evals)`: pairwise judging with position swap (EVL-4)
5. `test(evals)`: 50 human labels and judge agreement (EVL-5)
6. `feat(evals)`: comparison report, with and without the local model (EVL-3)
7. `feat(dashboard)`: request explorer (DSH-4)

**Done when**
- [ ] One command produces the table for always-large, always-small and cache-only
- [ ] Judge agreement and cache false-hit rate are reported
- [ ] A run stops at its spend cap

## v0.9 Cascade and recovery

**Issues**
1. `feat(routing)`: cascade for non-streaming requests (RTE-5)
2. `feat(recovery)`: conversation tracking in Redis (RPD-1)
3. `test(recovery)`: about 200 labelled retry / follow-up pairs
4. `feat(recovery)`: signals and frustration score, tuned on those pairs (RPD-2)
5. `feat(recovery)`: levels 0 and 1, caps, logging and dashboard panel (RPD-3, RPD-4)
6. `feat(api)`: feedback and frustration endpoints (RPD-6)
7. `feat(recovery)`: levels 2 and 3 (RPD-5)
8. `test(evals)`: simulated-user benchmark over four setups (RPD-7)

**Done when**
- [ ] Full four-configuration table exists; G2 is met or the miss is explained
- [x] Detection precision, recall and false-intervention rate are reported
- [x] A re-ask never returns the cached answer it is complaining about
- [ ] G6 is measured, including the extra cost of interventions

## v1.0 Hardening and launch

**Issues**
1. `test(infra)`: Locust load test; throughput and p95 overhead (EVL-6)
2. `perf`: fix what the load test finds
3. `chore(infra)`: production image and full Compose stack, two gateway instances
4. `docs`: security pass, README, architecture diagram, design decisions
5. `docs`: results write-up and 2-minute demo video

**Done when**
- [ ] G3 is measured under load
- [ ] Limits stay correct across two gateway instances
- [ ] A fresh clone runs with one command
- [ ] Every item in spec section 15 is ticked
