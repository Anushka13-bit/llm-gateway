-- No prompt text and no client-supplied ids: user_ref is a hash.
CREATE TABLE IF NOT EXISTS conversations (
  id UUID PRIMARY KEY,
  tenant_id INT NOT NULL REFERENCES tenants(id),
  user_ref TEXT NOT NULL,
  started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- For the latest question: how often it has been asked, and the score of the latest message.
  attempt_count INT NOT NULL,
  frustration_score DOUBLE PRECISION NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('ok', 'struggling'))
);
CREATE INDEX IF NOT EXISTS conversations_tenant_time ON conversations (tenant_id, last_seen_at DESC);

-- Rows exist only for messages that were judged to be a re-ask.
CREATE TABLE IF NOT EXISTS turn_signals (
  id BIGSERIAL PRIMARY KEY,
  trace_id UUID NOT NULL,
  conversation_id UUID NOT NULL REFERENCES conversations(id),
  signal_type TEXT NOT NULL,
  value DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS turn_signals_trace ON turn_signals (trace_id);

CREATE TABLE IF NOT EXISTS interventions (
  trace_id UUID PRIMARY KEY,
  conversation_id UUID NOT NULL REFERENCES conversations(id),
  tenant_id INT NOT NULL REFERENCES tenants(id),
  level INT NOT NULL,
  type TEXT NOT NULL,
  reason TEXT NOT NULL,
  extra_cost_usd NUMERIC(14,8) NOT NULL,
  -- NULL until the user's next message or rating. It stays NULL if they never come back.
  outcome TEXT CHECK (outcome IN ('resolved', 'repeated')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS interventions_tenant_time ON interventions (tenant_id, created_at DESC);

CREATE TABLE IF NOT EXISTS feedback (
  trace_id UUID PRIMARY KEY,
  tenant_id INT NOT NULL REFERENCES tenants(id),
  rating TEXT NOT NULL CHECK (rating IN ('up', 'down')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS feedback_tenant_time ON feedback (tenant_id, created_at DESC);
