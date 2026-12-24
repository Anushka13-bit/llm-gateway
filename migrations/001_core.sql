CREATE TABLE IF NOT EXISTS tenants (
  id SERIAL PRIMARY KEY,
  name TEXT UNIQUE NOT NULL,
  daily_budget_usd NUMERIC(12,6) NOT NULL DEFAULT 5,
  monthly_budget_usd NUMERIC(12,6) NOT NULL DEFAULT 100,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_keys (
  id SERIAL PRIMARY KEY,
  tenant_id INT NOT NULL REFERENCES tenants(id),
  key_hash TEXT UNIQUE NOT NULL,
  key_prefix TEXT NOT NULL,
  rpm_limit INT NOT NULL DEFAULT 60,
  tpm_limit INT NOT NULL DEFAULT 100000,
  allowed_models TEXT[],
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  revoked_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS requests (
  id BIGSERIAL PRIMARY KEY,
  trace_id UUID UNIQUE NOT NULL,
  tenant_id INT NOT NULL REFERENCES tenants(id),
  key_id INT NOT NULL REFERENCES api_keys(id),
  model_requested TEXT,
  model_used TEXT,
  backend TEXT,
  tokens_in INT,
  tokens_out INT,
  usage_estimated BOOLEAN NOT NULL DEFAULT false,
  cost_usd NUMERIC(14,8) NOT NULL DEFAULT 0,
  latency_ms DOUBLE PRECISION NOT NULL,
  upstream_ms DOUBLE PRECISION,
  status TEXT NOT NULL,
  http_status INT NOT NULL,
  stream BOOLEAN NOT NULL DEFAULT false,
  cache_status TEXT NOT NULL DEFAULT 'none',
  session_id TEXT,
  intervention TEXT NOT NULL DEFAULT 'none',
  error TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS requests_tenant_time ON requests (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS requests_time ON requests (created_at DESC);
