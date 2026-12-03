-- Step 2.1: interview sessions in Postgres.
--
-- Every table has user_id and Row Level Security on. The policies let a
-- logged-in user touch only their own rows (user_id = auth.uid()); a visitor
-- with no login gets nothing.
--
-- The backend uses the secret key, which skips RLS. Until Phase 6 adds real
-- logins the backend must filter every query by user_id itself (it does, in
-- backend/app/storage/supabase_store.py), using LOCAL_USER_ID from .env.
--
-- user_id has no foreign key to auth.users yet: the local id is not a real
-- login. Phase 6 adds that link plus a one-time "claim my data" step.

-- users: one row per person.
create table public.users (
    user_id      uuid primary key,
    display_name text,
    created_at   timestamptz not null default now()
);

-- resumes: kept apart from sessions so the resume can be deleted on its own.
create table public.resumes (
    resume_id    uuid primary key default gen_random_uuid(),
    user_id      uuid not null references public.users (user_id) on delete cascade,
    source       text,                 -- file name only, never the full path
    text         text not null,
    bullets      jsonb not null default '[]'::jsonb,  -- [{"id": "R1", "text": ..., "heading": ...}]
    content_hash text not null,        -- the same resume saved twice stays one row
    created_at   timestamptz not null default now(),
    unique (user_id, content_hash)
);

-- sessions: one row per interview.
create table public.sessions (
    session_id     uuid primary key,
    user_id        uuid not null references public.users (user_id) on delete cascade,
    resume_id      uuid references public.resumes (resume_id) on delete set null,
    candidate_name text not null,
    company        text not null,
    target_role    text not null,
    role_id        text not null,
    seniority      text not null,
    round_type     text not null,
    length_minutes int  not null check (length_minutes > 0),
    setup          jsonb not null,     -- SessionSetup without the resume text
    plan           jsonb,              -- RoundPlan
    notes          jsonb not null default '[]'::jsonb,
    status         text not null check (status in ('planning', 'interviewing', 'wrapping_up', 'done', 'ended_early')),
    summary        jsonb,              -- counts: answered, skipped, follow-ups, minutes ...
    started_at     timestamptz,
    ended_at       timestamptz,
    updated_at     timestamptz not null default now()
);
create index sessions_user_started on public.sessions (user_id, started_at desc);
create index sessions_resume on public.sessions (resume_id);

-- turns: one row per line spoken. Turn ids (t001 ...) repeat across
-- sessions, so the key is session id plus turn id.
create table public.turns (
    session_id     uuid not null references public.sessions (session_id) on delete cascade,
    turn_id        text not null,
    user_id        uuid not null references public.users (user_id) on delete cascade,
    speaker        text not null check (speaker in ('interviewer', 'candidate')),
    kind           text not null,
    text           text not null,
    spoken_at      timestamptz not null,
    question_id    text,
    triage_label   text,
    triage_reason  text,
    triage_missing text[],
    triage_by      text,
    written_by     text,               -- who wrote an interviewer line: code, a model or fallback
    primary key (session_id, turn_id)
);
create index turns_user on public.turns (user_id);
create index turns_label on public.turns (user_id, triage_label) where triage_label is not null;

-- question_records: one row per planned question.
create table public.question_records (
    session_id      uuid not null references public.sessions (session_id) on delete cascade,
    question_id     text not null,
    user_id         uuid not null references public.users (user_id) on delete cascade,
    position        int  not null,
    status          text not null check (status in ('pending', 'asked', 'answered', 'unanswered', 'skipped', 'timed_out')),
    follow_ups      int  not null default 0,
    minutes_planned int,
    minutes_used    numeric(5, 1) not null default 0,
    last_label      text,
    primary key (session_id, question_id)
);
create index question_records_user on public.question_records (user_id);

-- skills: current level per skill, with the turns that show it.
-- Nothing writes here until step 2.3.
create table public.skills (
    user_id    uuid not null references public.users (user_id) on delete cascade,
    skill      text not null,          -- like "quantifying impact"
    level      smallint not null check (level between 1 and 5),
    evidence   jsonb not null default '[]'::jsonb,  -- [{"session_id": ..., "turn_id": "t007"}]
    updated_at timestamptz not null default now(),
    primary key (user_id, skill)
);

-- Row Level Security: on for every table, own rows only.
do $$
declare
    t text;
begin
    foreach t in array array['users', 'resumes', 'sessions', 'turns', 'question_records', 'skills'] loop
        execute format('alter table public.%I enable row level security', t);
        execute format('create policy "%s: read own" on public.%I for select to authenticated using ((select auth.uid()) = user_id)', t, t);
        execute format('create policy "%s: add own" on public.%I for insert to authenticated with check ((select auth.uid()) = user_id)', t, t);
        execute format('create policy "%s: change own" on public.%I for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id)', t, t);
        execute format('create policy "%s: delete own" on public.%I for delete to authenticated using ((select auth.uid()) = user_id)', t, t);
    end loop;
end $$;
