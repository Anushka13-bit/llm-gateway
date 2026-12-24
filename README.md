# LLM Gateway

An OpenAI-compatible proxy in front of several LLM providers. Under construction: see [docs/plan.md](docs/plan.md) for progress and [project-spec.md](project-spec.md) for the full design.

## Develop

```bash
uv sync
docker compose up -d --wait
uv run python -m gateway.migrate
uv run pytest -n 4
```
