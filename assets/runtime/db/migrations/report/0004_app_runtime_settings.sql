CREATE TABLE IF NOT EXISTS app_runtime_settings (
  setting_id TEXT PRIMARY KEY,
  value_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at TEXT NOT NULL
);
