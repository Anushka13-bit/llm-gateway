CREATE EXTENSION IF NOT EXISTS vector;

-- The prompt itself is not stored, only its embedding and a fingerprint.
CREATE TABLE IF NOT EXISTS cache_entries (
  id BIGSERIAL PRIMARY KEY,
  tenant_id INT NOT NULL REFERENCES tenants(id),
  scope TEXT NOT NULL,
  fingerprint TEXT[] NOT NULL,
  embedding vector NOT NULL,
  response TEXT NOT NULL,
  model TEXT NOT NULL,
  tokens_in INT NOT NULL,
  tokens_out INT NOT NULL,
  hit_count INT NOT NULL DEFAULT 0,
  evicted_reason TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at TIMESTAMPTZ NOT NULL
);
-- Keep vectors inside the row. By default Postgres moves values this large elsewhere, and fetching
-- each one back makes a scan several times slower.
ALTER TABLE cache_entries ALTER COLUMN embedding SET STORAGE PLAIN;
CREATE INDEX IF NOT EXISTS cache_entries_scope ON cache_entries (tenant_id, scope) WHERE evicted_reason IS NULL;
CREATE INDEX IF NOT EXISTS cache_entries_expiry ON cache_entries (expires_at);
