CREATE TABLE IF NOT EXISTS spans (
  id BIGSERIAL PRIMARY KEY,
  trace_id UUID NOT NULL,
  seq INT NOT NULL,
  parent_seq INT,
  name TEXT NOT NULL,
  start_ts TIMESTAMPTZ NOT NULL,
  duration_ms DOUBLE PRECISION NOT NULL,
  attributes JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS spans_trace ON spans (trace_id, seq);
CREATE INDEX IF NOT EXISTS spans_name_time ON spans (name, start_ts DESC);
