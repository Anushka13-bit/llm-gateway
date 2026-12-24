# LLM Gateway: Project Spec

Status: draft for review, 2026-12-24.
Sources: *LLM Gateway Product Requirements Document* ("PRD") and *LLM Gateway Phased Build Guide* ("Guide").
This file is the source of truth. Where it differs from the PDFs, section 12 says why.
Build order and issues are in [docs/plan.md](docs/plan.md).

## 1. What we are building

A proxy server between applications and LLM providers. An app changes its base URL to the gateway and keeps using the OpenAI SDK. Because every model call passes through one place, the gateway can cache, route, limit, protect, trace and evaluate that traffic.

**Problems it solves:** unpredictable cost, no visibility into bad or slow answers, provider lock-in and outages, wasted spend on repeated or easy prompts, inconsistent safety checks, and no safe way to change models.

**Why this project:** it is a third-year portfolio project. It should show real backend work (async I/O, atomic counters, resilience, observability, load testing) together with LLM-specific work (semantic caching, cascades, evals). Every claim needs a measured number behind it.

**The distinctive part:** re-prompt detection. A user who rephrases the same question is signalling that the last answer failed. The gateway detects that and changes what it does next.

## 2. Goals

| ID | Goal | Target | Proven in |
|---|---|---|---|
| G1 | One OpenAI-compatible endpoint over several backends | 2 hosted + 1 local (Ollama) | v0.2 |
| G2 | Lower cost on a realistic workload | at least 30% cheaper, under 3% quality loss | v0.9 |
| G3 | Low gateway overhead | under 50 ms p95 on a cache miss, excluding provider time | v1.0 |
| G4 | Every request traceable | caller, model, tokens, cost, latency, cache and guardrail decisions | v0.3 |
| G5 | Eval harness that shows if a change is safe | cost / latency / quality table per configuration | v0.8 |
| G6 | Fewer re-prompts | at least 30% fewer attempts to resolution (simulated users) | v0.9 |

Targets are starting points. Replace them with measured figures, including when a target is missed.

**Non-goals:** training or hosting models, billing or signup, multi-region HA, every provider feature (images, fine-tuning), a polished UI.

## 3. Users and use cases

| Persona | Wants |
|---|---|
| App developer | Change one base URL; one key; stable behaviour; clear errors |
| Platform admin | Budgets, policies, spend by team, alerts |
| Quality engineer | Know if a cheaper model or new prompt is good enough before shipping |

- **UC1** An existing OpenAI SDK app works through the gateway. Supported request fields are listed in 7.1.
- **UC2** A team's daily budget runs out, and requests are rejected with a clear message.
- **UC3** A provider goes down, and requests fall back to another.
- **UC4** A phone number in a prompt is redacted before it leaves the system.
- **UC5** "Would a cheaper model have been good enough last week?" is answered by replaying stored traffic.

## 4. Architecture

```
Client (OpenAI SDK, curl)
        |
        v
+------------------- Gateway (FastAPI, stateless) --------------------+
| auth > rate limit > guardrails > re-prompt check > cache lookup     |
|                                                      | hit -> reply |
|                                                      v miss         |
|      route > budget reserve > provider call > output check          |
|              > settle cost > cache write > reply                    |
+--------+----------------------+-----------------------+-------------+
         |                      |                       |
       Redis                 Postgres                Providers
   rate limits,          tenants, keys,         hosted A, hosted B,
   budgets, sessions     requests, spans,       Ollama, mock (tests)
                         cache vectors, evals
                                |
                    Grafana, trace explorer, eval CLI
```

Every stage writes one span with its timing and decision.

**Order rules, and why:**

1. Rate limit first: it is the cheapest check.
2. Guardrails before the cache, so only redacted text is embedded or stored.
3. Re-prompt check before the cache lookup, so a retry never receives the same bad cached answer.
4. Route before the budget reserve, because the reservation needs the prices of the chosen backends.
5. Budget reserve after the cache lookup, because a hit costs nothing. A tenant with no budget left can therefore still get cache hits.

## 5. Requirements

P0 = must have for the demo, P1 = should have, P2 = stretch. IDs are used in GitHub issues.

### API
| ID | Pri | Requirement | Version |
|---|---|---|---|
| API-1 | P0 | `POST /v1/chat/completions`, OpenAI request and response shape | v0.1 |
| API-2 | P0 | Streaming over SSE as well as normal responses | v0.1 |
| API-3 | P0 | OpenAI-shaped errors: 400, 401, 402, 403, 429, 502, 503, 504 | v0.2 |
| API-4 | P1 | Response headers: trace ID, cache, model, cost | v0.3 |
| API-5 | P0 | `GET /v1/models` lists the aliases | v0.2 |

### Auth and tenancy
| ID | Pri | Requirement | Version |
|---|---|---|---|
| AUTH-1 | P0 | API keys per tenant, stored only as SHA-256 hashes | v0.2 |
| AUTH-2 | P1 | Allowed models per key | v0.2 |
| AUTH-3 | P2 | Key rotation and expiry | later |

### Limits and budgets
| ID | Pri | Requirement | Version |
|---|---|---|---|
| LIM-1 | P0 | Requests per minute per key: atomic token bucket in Redis | v0.4 |
| LIM-2 | P0 | Daily and monthly budget per tenant; reserve, then settle | v0.4 |
| LIM-3 | P1 | Tokens per minute | v0.4 |
| LIM-4 | P1 | Soft alert at 80% of budget | v0.4 |
| LIM-5 | P2 | Budgets per model | later |

### Guardrails
| ID | Pri | Requirement | Version |
|---|---|---|---|
| GRD-1 | P0 | Redact emails, phone numbers, card numbers (Luhn) and Aadhaar numbers | v0.6 |
| GRD-2 | P1 | Prompt-injection heuristics: flag, block or off | v0.6 |
| GRD-3 | P1 | Validate JSON output when the client asks for JSON | v0.6 |
| GRD-4 | P1 | Names and addresses with a small NER model | later, first to cut |
| GRD-5 | P2 | Injection classifier model | later |

### Semantic cache
| ID | Pri | Requirement | Version |
|---|---|---|---|
| CCH-1 | P0 | Local embedding, cosine lookup, serve above a threshold if numbers, symbols, opposites and word order agree | v0.7 |
| CCH-2 | P0 | Scope by tenant, model alias, system prompt and output-shaping options | v0.7 |
| CCH-3 | P0 | Threshold and TTL in config; opt-out per request and per tenant | v0.7 |
| CCH-4 | P1 | Skip for tools, high temperature and time-sensitive prompts | v0.7 |
| CCH-5 | P1 | Report the false-hit rate | v0.7, v0.8 |

### Routing and resilience
| ID | Pri | Requirement | Version |
|---|---|---|---|
| RTE-1 | P0 | Tiers in config, each with one or more backends | v0.2 |
| RTE-2 | P0 | Retry with backoff and jitter, then fall back | v0.5 |
| RTE-3 | P0 | Circuit breaker per provider | v0.5 |
| RTE-4 | P1 | Rule-based `auto` routing: length, keywords, tenant policy | v0.5 |
| RTE-5 | P1 | Cascade: cheap model, validate, escalate | v0.9 |
| RTE-6 | P2 | Learned router | later |

### Providers
| ID | Pri | Requirement | Version |
|---|---|---|---|
| PRV-1 | P0 | One adapter per API style, including streaming | v0.1, v0.2 |
| PRV-2 | P0 | Normalised usage and errors | v0.2 |
| PRV-3 | P1 | Prices in config for every backend | v0.3 |
| PRV-4 | P0 | Mock provider with configurable latency, error rate and token counts | v0.1 |

### Tracing and storage
| ID | Pri | Requirement | Version |
|---|---|---|---|
| TRC-1 | P0 | Trace ID per request, one span per stage | v0.3 |
| TRC-2 | P0 | One Postgres row per authenticated request, including rejected and cancelled ones | v0.2, v0.3 |
| TRC-3 | P1 | Prompt storage per tenant: `none` (default), `redacted` or `full`; retention period | v0.6 |
| TRC-4 | P1 | OpenTelemetry export | later |

### Dashboard
| ID | Pri | Requirement | Version |
|---|---|---|---|
| DSH-1 | P0 | Spend over time by tenant and model | v0.3 |
| DSH-2 | P0 | p50, p95, p99 latency and error rate | v0.3 |
| DSH-3 | P1 | Cache hit rate, fallbacks, saving versus always-large | v0.7, v0.9 |
| DSH-4 | P1 | Request explorer with full trace | v0.8 |

### Evals and load
| ID | Pri | Requirement | Version |
|---|---|---|---|
| EVL-1 | P0 | Replay prepared or stored prompts through a chosen configuration | v0.8 |
| EVL-2 | P0 | Score with validators and an LLM judge | v0.8 |
| EVL-3 | P0 | Comparison table: cost, latency, quality | v0.8 |
| EVL-4 | P1 | Pairwise judging with position swap | v0.8 |
| EVL-5 | P1 | Judge agreement on about 50 human-labelled examples | v0.8 |
| EVL-6 | P1 | Load test with throughput and p95 overhead | v1.0 |

### Re-prompt detection and recovery
| ID | Pri | Requirement | Version |
|---|---|---|---|
| RPD-1 | P0 | Track the last few turns per conversation in Redis | v0.9 |
| RPD-2 | P0 | Frustration score from near-duplicates and correction phrases | v0.9 |
| RPD-3 | P0 | Level 0 (skip and evict cache) and level 1 (stronger tier) | v0.9 |
| RPD-4 | P0 | Log signals and interventions; frustration-rate panel | v0.9 |
| RPD-5 | P1 | Level 2 (rewrite) and level 3 (clarifying question) | v0.9 |
| RPD-6 | P1 | `POST /v1/feedback` and a labelled dataset | v0.9 |
| RPD-7 | P1 | Simulated-user evaluation | v0.9 |
| RPD-8 | P2 | Level 4 handoff webhook, learned classifier | later |

**Other stretch ideas:** request hedging, prompt compression, provider-side prompt caching, Kubernetes, a Go or Rust hot path.

## 6. Tech stack

| Layer | Choice | Reason |
|---|---|---|
| Gateway | Python 3.12, FastAPI, httpx | Native async streaming, quick to build |
| Counters, sessions | Redis 7 with Lua | Atomic updates |
| Storage | Postgres 16 + pgvector, asyncpg | One database for logs and vectors |
| Embeddings | nomic-embed-text through Ollama, 768 dimensions | Free and local, with no machine-learning packages in the gateway. Any `/embeddings` endpoint works |
| Dashboard | Grafana; small Streamlit trace explorer | Fast to build |
| Evals | Python CLI, JSONL datasets | Reproducible |
| Load test | Locust | Python, like the rest |
| Packaging | Docker Compose, GitHub Actions | One command to run |

## 7. API

### 7.1 Client endpoints

- `POST /v1/chat/completions`. Supported: `model`, `messages` (text), `temperature`, `max_tokens`, `stream`, `response_format`. **Any other field that would change the answer, such as `tools` or image content, returns a clear 400.** It is never silently dropped.
- `GET /v1/models` returns `fast`, `balanced`, `best`, `auto`.
- `POST /v1/feedback` with a trace ID and a rating.

Request headers: `Authorization: Bearer gw-...`, `X-Cache: bypass`, `X-Session-Id`, `X-User-Id`.
Response headers: `X-Trace-Id`, `X-Gateway-Cache`, `X-Gateway-Model`, `X-Gateway-Cost-USD` (non-streaming only, since headers are sent before the cost is known), `X-Gateway-Flags`, `X-Gateway-Intervention`.

### 7.2 Admin endpoints (admin token, compared in constant time)

`POST /admin/keys`, `PUT /admin/budgets/{tenant_id}` with `daily_usd` and `monthly_usd`, `GET /admin/requests`, `GET /admin/traces/{trace_id}`, `GET /admin/frustration`. Eval runs start from the CLI; `POST /admin/evals` is deferred because nothing needs it yet.

### 7.3 Errors

| Status | Meaning |
|---|---|
| 400 | Invalid or unsupported request, or blocked by a guardrail |
| 401 / 403 | Bad key / model not allowed for this key |
| 402 / 429 | Budget exhausted / rate limited (with `Retry-After`) |
| 502 | All backends failed, or a provider rejected our credentials |
| 503 | A fail-closed dependency is down, or every breaker is open |
| 504 | Total deadline exceeded |

## 8. Data model

| Table | Key columns |
|---|---|
| tenants | name, daily_budget_usd, monthly_budget_usd, prompt_storage, retention_days, cache_answers |
| api_keys | tenant_id, key_hash, key_prefix, rpm_limit, tpm_limit, allowed_models, revoked_at |
| requests | trace_id, tenant_id, key_id, model_requested, model_used, backend, tokens_in, tokens_out, usage_estimated, cost_usd, latency_ms, upstream_ms, status, http_status, cache_status, session_id, intervention, error |
| request_payloads | trace_id, messages, response, expires_at (written only if the tenant allows it) |
| spans | trace_id, seq, parent_seq, name, start_ts, duration_ms, attributes |
| cache_entries | tenant_id, scope, fingerprint, embedding, response, model, tokens_in, tokens_out, expires_at, hit_count, evicted_reason. The prompt is not stored |
| conversations | tenant_id, user_ref, started_at, last_seen_at, attempt_count, frustration_score, status |
| turn_signals | request_id, conversation_id, signal_type, value |
| interventions | request_id, level, type, reason, extra_cost_usd, outcome |
| eval_runs / eval_results | config, dataset / example_id, output, cost_usd, latency_ms, quality_score, judge_notes |

Money is `NUMERIC` in Postgres, `Decimal` in Python and integer nano-dollars in Redis.

## 9. Key behaviours

**Budgets.** Reserve the worst-case cost (estimated input plus maximum output, at the priciest backend in the chain) in a single Lua script, then settle to the real cost. Release the reservation if nothing was billed.

**Streaming.** Forward chunks as they arrive and collect the full text. Wait for the first provider event before sending headers, so a total failure is a real 502 and not a 200. Fallback is possible only before that first event. On disconnect, cancel the upstream call, estimate the partial usage and still log the request.

**Cascade.** Non-streaming only, because the full answer must be validated first. Streaming requests are routed up front by rules.

**Re-prompt ladder.** Identify the conversation by `X-Session-Id`, or by key + user + 10-minute window. Combine signals into a score from 0 to 1:

| Level | Trigger | Action |
|---|---|---|
| 0 | First re-ask | Skip the cache and evict the previous entry |
| 1 | Score above 0.5 | Use a stronger tier |
| 2 | Score above 0.7 or third attempt, with at least two signals | Merge attempts into one clear prompt |
| 3 | Rewrite failed | Ask one clarifying question (per-tenant setting) |
| 4 | Still stuck | Flag for review and return a handoff message |

Thresholds are per tenant. Attempts and escalation spend are capped per conversation.

## 10. Non-functional requirements

- **Latency:** under 50 ms p95 overhead on a miss; cache hits well under 100 ms.
- **Throughput:** target several hundred requests per second against the mock on one machine; report the actual figure.
- **Failure policy:**

| Dependency or check | If it fails |
|---|---|
| Auth, budget | Fail closed (503) |
| Rate limiter | Fail open, log a warning |
| Cache, embeddings, re-prompt check | Fail open, treat as a miss |
| Guardrail set to `redact` or `flag` | Fail open, log an error |
| Guardrail set to `block` | Fail closed |
| Logging and tracing writes | Never fail the request; log an error |

- **Security:** keys hashed, provider keys only in the environment, no secrets or raw prompts in logs or error columns. The gateway refuses to start with a missing or default admin token.
- **Stateless:** shared state lives in Redis and Postgres. Circuit breakers are the one exception: each instance keeps its own.
- **Testing:** unit tests per component; integration tests against the mock provider. CI never calls a paid provider.

## 11. Evaluation plan

**Workload:** 200 to 500 prompts, labelled as FAQ near-duplicates, simple tasks or hard tasks.

**Configurations:** (1) always large, (2) always small, (3) cache only, (4) cache + cascade.

| Metric | Method |
|---|---|
| Cost | Sum of settled cost, including judge and escalation calls made at request time |
| Latency | p50 and p95 from request logs |
| Quality | Validators + LLM judge, checked against about 50 human labels |
| Cache | Hit rate; false-hit rate on judged hits |
| Guardrails | PII precision and recall; attack detection and false positives |
| Fallback | Success rate with a mock provider failing 30% of the time |
| Re-prompt detection | Precision, recall and F1 on about 200 labelled pairs; false interventions |
| Recovery | 100 simulated goals under four setups: none, escalate, + rewrite, full ladder |

Rules: the judge comes from a different model family than the candidates. Report savings with and without the free local model, because pricing it at $0 can make any result look good. State that simulated users are not real users.

## 12. Changes from the PDFs

The Guide says its code is an untested sketch. These points were corrected. Items marked *(ran it)* were confirmed by running the Guide's code.

| # | Source problem | What we do |
|---|---|---|
| 1 | The Guide promises phases 0 to 12, but the PDF ends after Phase 7 | Phases 8 to 12 are planned from the PRD |
| 2 | The cache is built before guardrails, so raw personal data would be stored | Guardrails (v0.6) come before the cache (v0.7) |
| 3 | Cascade and recovery are built before the eval harness | Evals (v0.8) come first, so v0.9 can be measured |
| 4 | Card `4111 1111 1111 1111` becomes `[AADHAAR] 1111`, leaking digits *(ran it)* | Match cards first, and use digit boundaries |
| 5 | Phone pattern corrupts 16-digit order numbers, misses `98765 43210`; Aadhaar without spaces is missed *(ran it)* | Digit boundaries, optional separators |
| 6 | If a breaker's probe gets a 400 or is cancelled, that provider is blocked forever *(ran it)* | Every probe outcome releases the probe |
| 7 | Sends `temperature` to Claude, which Claude Sonnet 5.6 rejects with a 400; the Haiku 5.5 and Opus 5.6 docs also say to omit it | The adapter drops it for those models |
| 8 | Defaults Claude to 1024 output tokens, but thinking counts toward that limit and is billed as output | Higher default, and reserve budget for it |
| 9 | Example prices are wrong: Opus 5.5 listed at $15/$75 per million tokens, actually $4/$20; Sonnet 5.5 at $3/$15, actually $2/$10 | Use current prices, with the date checked |
| 10 | Token estimate adds 15%, but newer Claude tokenizers produce about 30% more tokens | Margin set per backend |
| 11 | Budget reserve uses separate Redis calls, so parallel requests can wrongly reject each other and a crash can leak a reservation | One Lua script |
| 12 | Rejected requests (402, 429) raise before anything is logged | Log and trace every outcome |
| 13 | Unsupported fields such as `tools` are silently dropped | Return 400 |
| 14 | The mock provider is a fallback in the `fast` tier, so users could receive fake answers | Mock appears only in test config |
| 15 | UC5 replays past traffic, but no table stores prompts | Opt-in `request_payloads` table |
| 16 | Re-prompt detection is meant to reuse the cache embedding, but the cache skips multi-turn chats, where re-prompts happen | Embed the last user message whenever detection is on |
| 17 | HNSW index with tenant filters can miss valid matches | Exact search within a scope first; add an index only if measured as slow |
| 18 | Admin token defaults to `change-me` | Refuse to start |

Prices and Claude behaviour were checked against the Claude docs on 2026-12-24.

## 13. Risks

| Risk | Mitigation |
|---|---|
| Wrong cached answer | High threshold tuned on data, strict scope, measured false-hit rate |
| Judge bias | Position swap, different model family, human labels |
| Redaction misses data | Publish recall, default to storing no prompts |
| Follow-ups mistaken for retries | Two signals before level 2, tune on labelled pairs |
| Surprise bills | Mock by default, small datasets, hard limits set on provider accounts |
| Scope creep | P0 first; cut order below |

**Cut order if time runs short:** P2, then NER, then recovery levels 2 and 3, then the cascade. Never cut tracing, the cache or the evals: they produce the numbers.

## 14. Open decisions

| Decision | Default if not changed | Needed by |
|---|---|---|
| Second hosted provider | **Gemini**, chosen 2026-12-24, through its OpenAI-compatible endpoint. It can judge Claude answers, and Claude can judge its answers | v0.2 |
| Tier models | `fast`: Ollama, then Haiku 5.5; `balanced`: Sonnet 5.6; `best`: Opus 5.6 | v0.2 |
| Tool calling | Rejected with a 400 in v1 | v0.2 |
| Hosting for the demo | Local Docker Compose and a video | v1.0 |

## 15. Deliverables

- [ ] Gateway runs with one `docker compose` command
- [ ] Dashboard: spend, latency, cache
- [ ] Reproducible benchmark with results table
- [ ] Load test results with p95 overhead
- [ ] README with architecture diagram and trade-offs
- [ ] 2-minute demo video
- [ ] Write-up: what broke, what was measured, what to improve
