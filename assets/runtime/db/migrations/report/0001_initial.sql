CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS document_sessions (
  session_id TEXT PRIMARY KEY,
  template_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  saved_at TEXT,
  updated_at TEXT NOT NULL,
  preview_version TEXT NOT NULL DEFAULT '',
  warning_count INTEGER NOT NULL DEFAULT 0,
  attachment_count INTEGER NOT NULL DEFAULT 0,
  user_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  tenant_id TEXT NOT NULL DEFAULT 'local_tenant',
  user_department TEXT NOT NULL DEFAULT '',
  user_team TEXT NOT NULL DEFAULT '',
  revision INTEGER NOT NULL DEFAULT 0,
  model_profile_id TEXT NOT NULL DEFAULT '',
  model_provider TEXT NOT NULL DEFAULT '',
  model_name TEXT NOT NULL DEFAULT '',
  generation_mode TEXT NOT NULL DEFAULT '',
  source_summary TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'ready',
  missing_reason TEXT NOT NULL DEFAULT '',
  missing_detected_at TEXT NOT NULL DEFAULT '',
  manifest_key TEXT NOT NULL DEFAULT '',
  payload_key TEXT NOT NULL DEFAULT '',
  hwpx_key TEXT NOT NULL DEFAULT '',
  manifest_path TEXT NOT NULL DEFAULT '',
  payload_path TEXT NOT NULL DEFAULT '',
  hwpx_path TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS session_artifacts (
  artifact_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  storage_key TEXT NOT NULL,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  sha256 TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'ready'
);

CREATE TABLE IF NOT EXISTS document_generation_runs (
  run_id BIGSERIAL PRIMARY KEY,
  session_id TEXT,
  template_id TEXT NOT NULL,
  status TEXT NOT NULL,
  source_text TEXT NOT NULL DEFAULT '',
  attachment_ids_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  model_profile_id TEXT NOT NULL DEFAULT '',
  model_provider TEXT NOT NULL DEFAULT '',
  model_name TEXT NOT NULL DEFAULT '',
  generation_mode TEXT NOT NULL DEFAULT '',
  artifact_path TEXT NOT NULL DEFAULT '',
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_profiles (
  profile_id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  base_url TEXT NOT NULL DEFAULT '',
  timeout_seconds DOUBLE PRECISION NOT NULL DEFAULT 90,
  api_key_env TEXT NOT NULL DEFAULT 'OPENAI_API_KEY',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS template_model_settings (
  template_id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_template_model_settings (
  tenant_id TEXT NOT NULL,
  owner_user_id TEXT NOT NULL,
  template_id TEXT NOT NULL,
  profile_id TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (tenant_id, owner_user_id, template_id)
);

CREATE TABLE IF NOT EXISTS role_model_settings (
  role_id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS document_audit_events (
  event_id TEXT PRIMARY KEY,
  event_type TEXT NOT NULL,
  actor_user_id TEXT NOT NULL,
  tenant_id TEXT NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  session_revision INTEGER,
  job_id TEXT NOT NULL DEFAULT '',
  changed_paths_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS press_release_reference_index (
  sample_id TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  sub_category TEXT NOT NULL DEFAULT '',
  reference_excerpt TEXT NOT NULL DEFAULT '',
  keywords_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  risk_flags_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  quality_score INTEGER NOT NULL DEFAULT 0,
  review_status TEXT NOT NULL DEFAULT '',
  structure_path TEXT NOT NULL DEFAULT '',
  source_path TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS press_release_reference_embedding (
  sample_id TEXT NOT NULL,
  embedding_model TEXT NOT NULL,
  embedding_dim INTEGER NOT NULL DEFAULT 0,
  content_hash TEXT NOT NULL DEFAULT '',
  embedding VECTOR NOT NULL,
  indexed_at TEXT NOT NULL,
  source_updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (sample_id, embedding_model)
);

CREATE TABLE IF NOT EXISTS speech_material_reference_index (
  sample_id TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '',
  source_name TEXT NOT NULL DEFAULT '',
  speaker_title TEXT NOT NULL DEFAULT '',
  event_type TEXT NOT NULL DEFAULT '',
  audience_type TEXT NOT NULL DEFAULT '',
  reference_excerpt TEXT NOT NULL DEFAULT '',
  keywords_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  risk_flags_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  quality_score INTEGER NOT NULL DEFAULT 0,
  review_status TEXT NOT NULL DEFAULT '',
  structure_path TEXT NOT NULL DEFAULT '',
  source_path TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS major_work_block_index (
  block_id TEXT NOT NULL,
  embedding_model TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  work_type TEXT NOT NULL DEFAULT '',
  department TEXT NOT NULL DEFAULT '',
  team TEXT NOT NULL DEFAULT '',
  user_id TEXT NOT NULL DEFAULT '',
  tenant_id TEXT NOT NULL DEFAULT 'local_tenant',
  index_namespace TEXT NOT NULL DEFAULT '',
  basis_start_date TEXT NOT NULL DEFAULT '',
  basis_end_date TEXT NOT NULL DEFAULT '',
  source_scope TEXT NOT NULL DEFAULT '',
  source_label TEXT NOT NULL DEFAULT '',
  source_session_id TEXT NOT NULL DEFAULT '',
  source_path TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  body_text TEXT NOT NULL DEFAULT '',
  lines_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  structure_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  keywords_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  embedding_dim INTEGER NOT NULL DEFAULT 0,
  embedding_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  indexed_at TEXT NOT NULL,
  PRIMARY KEY (block_id, embedding_model)
);

CREATE TABLE IF NOT EXISTS workflow_jobs (
  job_id TEXT PRIMARY KEY,
  job_type TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'expired')),
  owner_user_id TEXT NOT NULL,
  tenant_id TEXT NOT NULL DEFAULT 'local_tenant',
  session_id TEXT,
  base_revision INTEGER,
  idempotency_key TEXT NOT NULL DEFAULT '',
  attempt_count INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 1,
  locked_by TEXT NOT NULL DEFAULT '',
  lease_expires_at TEXT NOT NULL DEFAULT '',
  payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  progress_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  result_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  error_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  expires_at TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS workflow_jobs_idempotency_idx
ON workflow_jobs (tenant_id, owner_user_id, job_type, idempotency_key)
WHERE idempotency_key != '';

CREATE TABLE IF NOT EXISTS session_write_locks (
  session_id TEXT PRIMARY KEY,
  owner_job_id TEXT NOT NULL,
  fencing_token TEXT NOT NULL,
  lease_expires_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_edit_proposals (
  session_id TEXT PRIMARY KEY,
  reservation_id TEXT NOT NULL,
  owner_job_id TEXT NOT NULL,
  base_revision INTEGER NOT NULL DEFAULT 0,
  target_paths_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  lease_expires_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_diagnostics (
  event_id TEXT PRIMARY KEY,
  event_type TEXT NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  owner_job_id TEXT NOT NULL DEFAULT '',
  diagnostics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rhwp_sidecar_leases (
  lease_token TEXT PRIMARY KEY,
  acquired_at DOUBLE PRECISION NOT NULL,
  lease_expires_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS user_render_settings (
  tenant_id TEXT NOT NULL,
  owner_user_id TEXT NOT NULL,
  settings_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (tenant_id, owner_user_id)
);
