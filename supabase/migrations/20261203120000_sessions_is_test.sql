-- Step 2.3a: practice test sessions are saved but left out of skill levels and memory.
alter table public.sessions add column is_test boolean not null default false;
