# LLM Gateway

OpenAI-compatible proxy in front of several LLM providers. It adds auth, limits, budgets, guardrails, semantic caching, routing, tracing, evals and re-prompt recovery.

- [project-spec.md](project-spec.md): requirements, architecture, API, data model. The source of truth. Read section 12 before copying code from the original PDF guide; it lists known bugs.
- [docs/plan.md](docs/plan.md): versions, issues, acceptance checks.

**Status:** planning. No code yet. Update this line, and add a Commands section with real, tested commands, as part of v0.1.

## Stack

Python 3.12, FastAPI, httpx, asyncpg, redis.asyncio, Postgres 16 + pgvector, Redis 7, pytest, Docker Compose. The machine's default `python3` is newer, so create the virtual environment with `python3.12`.

## Workflow

1. Every change starts from a GitHub issue in the current version's milestone.
2. Branch from an up-to-date `main`: `feat/12-streaming-proxy`, also `fix/`, `docs/`, `test/`, `chore/`, `refactor/`.
3. Commits follow Conventional Commits: `feat(cache): scope entries by tenant`.
4. One issue per PR. The PR body has: what and why, how it was tested, and `Closes #12`.
5. CI must be green. Squash merge, then delete the branch. Never push directly to `main`.
6. When a milestone is finished, tag `v0.N.0` and publish a GitHub release with the measured results.

Ask before merging, tagging or publishing a release. If scope changes, update the spec in the same PR.

Labels: `type:feature|bug|docs|test|chore`, `priority:p0|p1|p2`, `area:api|auth|limits|guardrails|cache|routing|providers|tracing|dashboard|evals|recovery|infra`.

## Code rules

- Everything on the request path is async. Run embedding in a thread.
- Money: `NUMERIC` in Postgres, `Decimal` in Python, integer micro-dollars in Redis. Never float.
- Check-and-update in Redis is one Lua script.
- Every request leaves a `requests` row and spans, including rejected, failed and cancelled ones.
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
