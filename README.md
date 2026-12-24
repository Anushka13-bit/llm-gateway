# LLM Gateway

An OpenAI-compatible proxy in front of several LLM providers. Under construction: see [docs/plan.md](docs/plan.md) for progress and [project-spec.md](project-spec.md) for the full design.

## Develop

```bash
uv sync
docker compose up -d --wait
uv run python -m gateway.migrate
uv run pytest -n 4
```

## What is stored

- Prompts and answers are not logged unless a tenant's `prompt_storage` is `redacted` or `full`.
- The semantic cache is separate and on by default. It keeps answers as plain text for `ttl_hours` (24 by default), even when `prompt_storage` is `none`. An answer can repeat private details from its question.
- To turn the cache off for a tenant and delete its saved answers, send `{"prompt_storage": "none", "cache_answers": false}` to `PUT /admin/storage/{tenant_id}`. For one request, send `X-Cache: bypass`.
