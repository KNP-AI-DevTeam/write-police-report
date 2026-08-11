ALTER TABLE workflow_jobs
ADD COLUMN IF NOT EXISTS queue_sequence BIGINT;

CREATE SEQUENCE IF NOT EXISTS workflow_jobs_queue_sequence_seq;

WITH base AS (
  SELECT COALESCE(MAX(queue_sequence), 0) AS start_sequence
  FROM workflow_jobs
  WHERE queue_sequence IS NOT NULL
    AND queue_sequence > 0
),
ordered AS (
  SELECT
    job_id,
    (SELECT start_sequence FROM base)
      + row_number() OVER (ORDER BY created_at, job_id) AS assigned_sequence
  FROM workflow_jobs
  WHERE queue_sequence IS NULL
    OR queue_sequence <= 0
)
UPDATE workflow_jobs AS jobs
SET queue_sequence = ordered.assigned_sequence
FROM ordered
WHERE jobs.job_id = ordered.job_id;

SELECT setval(
  'workflow_jobs_queue_sequence_seq',
  COALESCE((SELECT MAX(queue_sequence) FROM workflow_jobs), 0) + 1,
  false
);

ALTER TABLE workflow_jobs
ALTER COLUMN queue_sequence SET DEFAULT nextval('workflow_jobs_queue_sequence_seq');

ALTER TABLE workflow_jobs
ALTER COLUMN queue_sequence SET NOT NULL;

CREATE INDEX IF NOT EXISTS document_sessions_history_lookup_idx
ON document_sessions (
  tenant_id,
  (COALESCE(NULLIF(owner_user_id, ''), user_id, '')),
  updated_at DESC,
  session_id
)
WHERE COALESCE(saved_at, '') != '';

CREATE INDEX IF NOT EXISTS document_sessions_saved_cleanup_idx
ON document_sessions (updated_at, session_id)
WHERE COALESCE(saved_at, '') != '';

CREATE INDEX IF NOT EXISTS document_generation_runs_updated_idx
ON document_generation_runs (updated_at, run_id);

CREATE INDEX IF NOT EXISTS document_audit_events_session_created_idx
ON document_audit_events (tenant_id, session_id, created_at DESC, event_id);

CREATE INDEX IF NOT EXISTS workflow_jobs_owner_tenant_status_updated_idx
ON workflow_jobs (tenant_id, owner_user_id, status, created_at DESC, queue_sequence DESC, job_id DESC);

CREATE INDEX IF NOT EXISTS workflow_jobs_claimable_fifo_idx
ON workflow_jobs (job_type, queue_sequence, job_id)
WHERE status = 'queued' AND attempt_count < max_attempts;

CREATE INDEX IF NOT EXISTS workflow_jobs_running_lease_idx
ON workflow_jobs (job_type, lease_expires_at)
WHERE status = 'running' AND lease_expires_at != '';

CREATE INDEX IF NOT EXISTS workflow_jobs_terminal_expires_idx
ON workflow_jobs (expires_at)
WHERE status IN ('succeeded', 'failed', 'cancelled', 'expired') AND expires_at != '';

CREATE INDEX IF NOT EXISTS press_release_reference_embedding_model_idx
ON press_release_reference_embedding (embedding_model, embedding_dim, indexed_at DESC, sample_id);

CREATE INDEX IF NOT EXISTS speech_material_reference_embedding_model_idx
ON speech_material_reference_embedding (embedding_model, embedding_dim, indexed_at DESC, sample_id);

CREATE INDEX IF NOT EXISTS major_work_block_namespace_model_idx
ON major_work_block_index (embedding_model, index_namespace, block_id);
