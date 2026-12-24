# LLM Gateway

One OpenAI-compatible endpoint in front of Claude, Gemini and local models. Point an app's `base_url` at it and every model call gets limits, budgets, caching, fallback, guardrails and a full trace.

What sets it apart: it notices when a user **asks the same thing again**, which means the last answer failed. It then stops repeating that answer and tries something better.

## Try it

Needs Docker only. Answers come from a fake provider, so no API keys and no cost.

```bash
docker compose -f compose.stack.yaml up --build -d --wait
docker compose -f compose.stack.yaml exec gateway python -m scripts.create_key demo
curl localhost:8000/v1/chat/completions -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'
```

This starts two gateways behind a small balancer, Postgres, Redis and Grafana (port 3001). The top of [compose.stack.yaml](compose.stack.yaml) says how to read the generated passwords and how to use real providers.

Any OpenAI SDK works:

```python
client = OpenAI(base_url="http://localhost:8000/v1", api_key="<key>")
client.chat.completions.create(model="balanced", messages=[...])
```

`model` is a tier: `fast`, `balanced`, `best`, or `auto` to let the gateway choose. Tiers, prices and every feature below are set in [configs/gateway.yaml](configs/gateway.yaml).

## How a request flows

```mermaid
flowchart LR
  app[Your app] --> auth[Key and rate limit]
  auth --> guard[Hide personal data,<br/>flag injection]
  guard --> again{Asked<br/>before?}
  again -- no --> cache{In cache?}
  cache -- yes --> reply[Reply]
  cache -- no --> budget[Choose tier,<br/>reserve budget]
  again -- yes, skip cache --> budget
  budget --> call[Call provider:<br/>retry, then fall back]
  call --> settle[Charge real cost,<br/>save to cache]
  settle --> reply
  auth & cache & again & budget -.-> redis[(Redis:<br/>limits, budgets,<br/>conversations)]
  cache & settle -.-> pg[(Postgres:<br/>traces, cache)]
  pg -.-> grafana[Grafana and<br/>request explorer]
```

## Design decisions

- **Budgets are reserved before the call and corrected after it.** Checking first and charging later lets parallel requests overspend. The reservation is one Lua script in Redis, so two gateways share one limit.
- **Guardrails run before the cache**, so personal data that they find is never embedded or stored in it.
- **Similar is not the same.** "Convert 5 km" and "convert 6 km" have almost equal embeddings. A cache hit also needs matching numbers, symbols, opposites and word order.
- **If a helper breaks, the request usually goes on.** Without the cache or conversation tracking, users still get an answer. The full table is in [section 10 of the spec](project-spec.md).
- **No money in floats.** `Decimal` in Python, `NUMERIC` in Postgres, whole nano-dollars in Redis.
- **The judge comes from another maker than the models it scores**, because models favour answers like their own.

## Measured

@@RESULTS@@

[CHANGELOG.md](CHANGELOG.md) has the commands, the conditions and what each number does not show.

## Compare setups

```bash
uv run python -m evals.compare --run first --cap 2.00 --judge judge
```

Prints cost, speed and quality for each setup and stops at the spend cap. It needs a running gateway, `ADMIN_TOKEN` and real provider keys.

## Develop

```bash
uv sync
docker compose up -d --wait              # databases only
cp .env.example .env                     # set ADMIN_TOKEN and provider keys
uv run python -m gateway.migrate
uv run python -m scripts.create_key team-a
uv run uvicorn gateway.main:create_app --factory --port 8000
uv run pytest -n 4                       # never calls a paid API
```

With [Ollama](https://ollama.com), `ollama pull nomic-embed-text` turns on matching of reworded questions. Without it, the cache finds nothing.

[project-spec.md](project-spec.md) has the full design and [docs/plan.md](docs/plan.md) the build order.

## What is stored

- Prompts and answers are not logged unless a tenant's `prompt_storage` is `redacted` or `full`.
- The semantic cache is separate and on by default. It keeps answers as plain text for `ttl_hours` (24 by default), even when `prompt_storage` is `none`. An answer can repeat private details from its question.
- To turn the cache off for a tenant and delete its saved answers, send `{"prompt_storage": "none", "cache_answers": false}` to `PUT /admin/storage/{tenant_id}`. For one request, send `X-Cache: bypass`.
