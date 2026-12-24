ALTER TABLE tenants ADD COLUMN IF NOT EXISTS cache_answers BOOLEAN NOT NULL DEFAULT true;

-- One live entry per exact question. Older copies go first, or the index could not be built.
DELETE FROM cache_entries a USING cache_entries b
WHERE a.id < b.id AND a.tenant_id = b.tenant_id AND a.scope = b.scope AND a.fingerprint[3] = b.fingerprint[3]
  AND a.evicted_reason IS NULL AND b.evicted_reason IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS cache_entries_question
  ON cache_entries (tenant_id, scope, (fingerprint[3])) WHERE evicted_reason IS NULL;
