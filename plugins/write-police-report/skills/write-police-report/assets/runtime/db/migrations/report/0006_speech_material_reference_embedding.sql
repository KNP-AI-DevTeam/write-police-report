CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS speech_material_reference_embedding (
  sample_id TEXT NOT NULL,
  embedding_model TEXT NOT NULL,
  embedding_dim INTEGER NOT NULL DEFAULT 0,
  content_hash TEXT NOT NULL DEFAULT '',
  embedding VECTOR NOT NULL,
  indexed_at TEXT NOT NULL,
  source_updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (sample_id, embedding_model)
);
