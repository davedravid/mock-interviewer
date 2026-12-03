-- Step 3.1: grader scores, contested scores and the saved debrief.

create table public.grades (
    session_id     uuid not null references public.sessions (session_id) on delete cascade,
    question_id    text not null,
    dimension      text not null check (dimension in ('structure', 'depth', 'impact', 'ownership', 'communication')),
    user_id        uuid not null references public.users (user_id) on delete cascade,
    score          smallint not null check (score between 1 and 5),
    reason         text not null default '',
    quote          text,
    turn_id        text,
    verified       boolean not null,              -- the quote is word for word in the cited turn
    low_confidence boolean not null default false,
    graded_by      text not null,                 -- model label
    graded_at      timestamptz not null default now(),
    primary key (session_id, question_id, dimension)
);
create index grades_user_idx on public.grades (user_id);

create table public.contests (
    contest_id  uuid primary key default gen_random_uuid(),
    user_id     uuid not null references public.users (user_id) on delete cascade,
    session_id  uuid not null references public.sessions (session_id) on delete cascade,
    question_id text not null,
    dimension   text not null,
    score       smallint not null,                -- the grader's score when contested
    quote       text,
    turn_id     text,
    reason      text not null,
    my_score    smallint check (my_score between 1 and 5),
    for_eval    boolean not null default true,    -- flagged for the step 3.2 eval set
    created_at  timestamptz not null default now()
);
create index contests_user_idx on public.contests (user_id);

alter table public.sessions add column debrief jsonb, add column graded_at timestamptz;

-- Row Level Security on both new tables, own rows only, like every other table.
do $$
declare
    t text;
begin
    foreach t in array array['grades', 'contests'] loop
        execute format('alter table public.%I enable row level security', t);
        execute format('create policy "%s: read own" on public.%I for select to authenticated using ((select auth.uid()) = user_id)', t, t);
        execute format('create policy "%s: add own" on public.%I for insert to authenticated with check ((select auth.uid()) = user_id)', t, t);
        execute format('create policy "%s: change own" on public.%I for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id)', t, t);
        execute format('create policy "%s: delete own" on public.%I for delete to authenticated using ((select auth.uid()) = user_id)', t, t);
    end loop;
end $$;
