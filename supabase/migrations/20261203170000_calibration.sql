-- Step 3.2: the human calibration set. The answers judges score (with a
-- hidden key saying which ones are synthetic) and the scores they give.

create table public.calibration_answers (
    user_id     uuid not null references public.users (user_id) on delete cascade,
    answer_id   text not null,                -- "A07", the id judges see
    question    text not null,
    answer_text text not null,                -- exactly what the judges read
    synthetic   boolean not null,             -- the hidden key, never exported
    session_id  uuid references public.sessions (session_id) on delete set null,
    question_id text,                         -- bank id
    turn_ids    text[] not null default '{}',
    created_at  timestamptz not null default now(),
    primary key (user_id, answer_id)
);

create table public.human_scores (
    user_id       uuid not null,
    answer_id     text not null,
    judge         text not null,
    structure     smallint not null check (structure between 1 and 5),
    depth         smallint not null check (depth between 1 and 5),
    impact        smallint not null check (impact between 1 and 5),
    ownership     smallint not null check (ownership between 1 and 5),
    communication smallint not null check (communication between 1 and 5),
    note          text,
    imported_at   timestamptz not null default now(),
    primary key (user_id, answer_id, judge),
    foreign key (user_id, answer_id) references public.calibration_answers (user_id, answer_id) on delete cascade
);

-- Row Level Security on both new tables, own rows only, like every other table.
do $$
declare
    t text;
begin
    foreach t in array array['calibration_answers', 'human_scores'] loop
        execute format('alter table public.%I enable row level security', t);
        execute format('create policy "%s: read own" on public.%I for select to authenticated using ((select auth.uid()) = user_id)', t, t);
        execute format('create policy "%s: add own" on public.%I for insert to authenticated with check ((select auth.uid()) = user_id)', t, t);
        execute format('create policy "%s: change own" on public.%I for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id)', t, t);
        execute format('create policy "%s: delete own" on public.%I for delete to authenticated using ((select auth.uid()) = user_id)', t, t);
    end loop;
end $$;
