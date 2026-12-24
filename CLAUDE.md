# LLM Gateway

OpenAI-compatible proxy in front of several LLM providers. It adds auth, limits, budgets, guardrails, semantic caching, routing, tracing, evals and re-prompt recovery.

- [project-spec.md](project-spec.md): requirements, architecture, API, data model. The source of truth. Read section 12 before copying code from the original PDF guide; it lists known bugs.
- [docs/plan.md](docs/plan.md): versions, issues, acceptance checks.

**Status:** v1.0 code done, not tagged. Still to do: real cost and quality numbers (needs provider keys), 50 human labels, demo video. See [docs/results.md](docs/results.md) and [CHANGELOG.md](CHANGELOG.md).

## Commands

```bash
uv sync                              # install
docker compose up -d --wait          # Postgres on 5544, Redis on 6380
uv run python -m gateway.migrate     # apply migrations, safe to repeat
uv run pytest -q -n 4                     # tests; need both databases
uv run ruff check . && uv run ruff format .
uv run python -m scripts.create_key team-a
uv run uvicorn gateway.main:create_app --factory --port 8000
uv run python -m scripts.load         # load test; empties Redis database 15
docker compose -f compose.stack.yaml up --build -d --wait   # whole product, fake provider
```

## Stack

Python 3.12 managed by uv, FastAPI, httpx, asyncpg, redis.asyncio, Postgres 16 + pgvector, Redis 7, pytest, Docker Compose.

## Workflow

1. Every change starts from a GitHub issue in the current version's milestone.
2. Branch from an up-to-date `main`: `feat/12-streaming-proxy`, also `fix/`, `docs/`, `test/`, `chore/`, `refactor/`.
3. Commits follow Conventional Commits: `feat(cache): scope entries by tenant`.
4. Closely coupled issues may share a PR. The PR body has: what and why, how it was tested, and a `Closes #12` line per issue.
5. CI must be green. Use a merge commit, then delete the branch. Never push directly to `main`.
6. When a milestone is finished, update CHANGELOG.md, tick its checks in docs/plan.md, update the status above and tag `v0.N.0`.

Ask before publishing a release or making the repo public. If scope changes, update the spec in the same PR.

Labels: `type:feature|bug|docs|test|chore`, `priority:p0|p1|p2`, `area:api|auth|limits|guardrails|cache|routing|providers|tracing|dashboard|evals|recovery|infra`.

## Code rules

- Everything on the request path is async.
- Money: `NUMERIC` in Postgres, `Decimal` in Python, integer nano-dollars in Redis. Never float.
- Check-and-update in Redis is one Lua script.
- Every authenticated request leaves a `requests` row and spans, including rejected, failed and cancelled ones.
- Every budget reservation is settled or released on every exit path.
- Follow the failure policy table in spec section 10.
- Unsupported request fields return 400. Never drop them silently.
- Never log or store raw prompts, keys or provider error bodies that may echo a prompt.
- Migrations are numbered SQL files that are safe to re-run.
- Model names and prices live in config with the date checked. Look them up in provider docs, not from memory.
- The mock provider never appears in a non-test config.

## Tests

- Each PR tests the behaviour it adds, including the failure path.
- Integration tests use the mock provider. CI never calls a paid API.
- Limits and budgets need a concurrency test.
- Report only numbers that were actually measured, with the command that produced them.
