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

CREATE INDEX IF NOT EXISTS workflow_jobs_queue_fifo_idx
ON workflow_jobs (status, job_type, queue_sequence, job_id);

UPDATE workflow_jobs AS jobs
SET payload_json = jsonb_set(
  jobs.payload_json,
  '{headers}',
  COALESCE(
    (
      SELECT jsonb_object_agg(header_items.key, header_items.value)
      FROM jsonb_each(jobs.payload_json -> 'headers') AS header_items(key, value)
      WHERE lower(header_items.key) != 'authorization'
    ),
    '{}'::jsonb
  ),
  true
)
WHERE jsonb_typeof(jobs.payload_json -> 'headers') = 'object'
  AND EXISTS (
    SELECT 1
    FROM jsonb_each(jobs.payload_json -> 'headers') AS header_items(key, value)
    WHERE lower(header_items.key) = 'authorization'
  );
