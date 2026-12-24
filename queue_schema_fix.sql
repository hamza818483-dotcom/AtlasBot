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

-- Bot table audit fix (2026-12-24, Quiz Bot sob table check)
-- Bot anon key diye use kore emon baki bhanga table:
-- active_quizzes: RLS on, policy nai, anon grant nai (42501) ->
--   save/get/remove active quiz bhanga chilo.
-- prompts: RLS on, policy nai, anon grant chilo kintu RLS block ->
--   anon select 0 row (11 row thaka sotteo), insert/update bhanga.
-- classes: insert/update policy chilo, SELECT policy chilo na ->
--   class add holeo get_classes faka asto.
grant select, insert, update, delete on public.active_quizzes to anon;
grant select, insert, update, delete on public.prompts to anon;
grant select, insert, update, delete on public.classes to anon;
grant usage, select on sequence public.prompts_id_seq to anon;
grant usage, select on sequence public.classes_id_seq to anon;
alter table public.active_quizzes disable row level security;
alter table public.prompts disable row level security;
drop policy if exists "Allow all select" on public.classes;
create policy "Allow all select" on public.classes
  for select to public using (true);
