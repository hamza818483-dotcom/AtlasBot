-- Preread system (2026-12-21): NO schema change required.
-- Preread row atlasbot_queue tei jay (kind='preread', prompt_type='preread'),
-- notes atlasbot_mcq_cache e prompt_type='preread' hishebe save hoy
-- (file_unique_id key, existing on_conflict upsert diyei).
--
-- Optional speed index (chaile Supabase SQL editor e chalao, na chalaleo
-- system cholbe):
create index if not exists idx_atlasbot_queue_preread_active
  on atlasbot_queue (file_unique_id, prompt_type, status);

-- Notes cleanup server nijei kore (recover e 7 din er purono preread
-- cache row delete). Manual cleanup chaile:
-- delete from atlasbot_mcq_cache
--  where prompt_type = 'preread'
--    and created_at < now() - interval '7 days';
