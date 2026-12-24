ALTER TABLE tenants ADD COLUMN IF NOT EXISTS prompt_storage TEXT NOT NULL DEFAULT 'none'
  CHECK (prompt_storage IN ('none', 'redacted', 'full'));
ALTER TABLE tenants ADD COLUMN IF NOT EXISTS retention_days INT NOT NULL DEFAULT 30 CHECK (retention_days > 0);

CREATE TABLE IF NOT EXISTS request_payloads (
  trace_id UUID PRIMARY KEY,
  tenant_id INT NOT NULL REFERENCES tenants(id),
  messages JSONB NOT NULL,
  response TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS request_payloads_expiry ON request_payloads (expires_at);
