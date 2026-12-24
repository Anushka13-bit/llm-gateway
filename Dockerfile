FROM python:3.12-slim AS build
RUN pip install --no-cache-dir uv==0.8.15
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev

FROM python:3.12-slim AS base
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
WORKDIR /app
# The secrets folder belongs to the app user, so a named volume mounted there does too.
RUN useradd --uid 10001 --no-create-home app && install -d -o app -m 755 /run/secrets
COPY --from=build /app/.venv .venv
COPY gateway gateway
COPY migrations migrations
COPY configs/gateway.yaml configs/
COPY scripts/__init__.py scripts/create_key.py scripts/
USER app
EXPOSE 8000
HEALTHCHECK --interval=5s --timeout=3s --retries=12 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]
CMD ["uvicorn", "gateway.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "20"]

# DEMO ONLY: adds the fake provider, its config and a small load balancer.
FROM base AS demo
COPY configs/demo.yaml configs/
COPY mock_provider mock_provider
COPY scripts/balance.py scripts/

# The default target, without anything fake in it.
FROM base AS gateway
