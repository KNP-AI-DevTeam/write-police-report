UPDATE document_generation_runs
SET source_text = ''
WHERE COALESCE(source_text, '') != '';

UPDATE document_sessions
SET source_summary = ''
WHERE COALESCE(source_summary, '') != '';

UPDATE workflow_jobs
SET payload_json = jsonb_set(
  payload_json,
  '{request}',
  (((payload_json -> 'request')
    - 'source_title'
    - 'source_text'
    - 'region_police_context_text'
    - 'speech_material_context'
    - 'user_prompt')::jsonb),
  false
)
WHERE payload_json ? 'request';
