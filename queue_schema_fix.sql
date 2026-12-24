-- AtlasBot queue DB access fix (2026-12-24)
-- Root cause: atlasbot_queue te anon role er kono privilege chilo na
-- (42501 permission denied) ar atlasbot_queue + atlasbot_mcq_cache duita
-- tei RLS on, kono policy nai. Bot/exam_server anon key diye DB access
-- kore, tai recover select 500 hoto, cache select faka asto, insert
-- RLS violate korto. Claim empty thakle memory theke 200 asto bole
-- bug ta dhora pore nai.
-- Fix applied live 2026-12-24 via Supabase Management API; DB restore
-- hole ei SQL abar chalate hobe.
grant select, insert, update, delete on public.atlasbot_queue to anon;
grant select, insert, update, delete on public.atlasbot_mcq_cache to anon;
alter table public.atlasbot_queue disable row level security;
alter table public.atlasbot_mcq_cache disable row level security;
