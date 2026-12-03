-- Step 2.2: the story bank, searchable by meaning with pgvector.
--
-- A story's embedding is 768 numbers from nomic-embed-text. Stories with
-- similar meaning get nearby numbers, so "nearest embedding" means "closest
-- story". embedding_model records which model made the numbers, since
-- numbers from different models cannot be compared.

create extension if not exists vector with schema extensions;

create table public.stories (
    story_id        uuid primary key default gen_random_uuid(),
    user_id         uuid not null references public.users (user_id) on delete cascade,
    resume_id       uuid references public.resumes (resume_id) on delete set null,
    title           text not null,
    job_heading     text not null default '',
    situation       text not null default '',
    action          text not null default '',
    result          text not null default '',
    metrics         text[] not null default '{}',
    tags            text[] not null default '{}',
    source_bullets  text[] not null default '{}',     -- like {R5, R11}
    status          text not null default 'draft' check (status in ('draft', 'approved')),
    needs_detail    text[] not null default '{}',     -- what the resume does not say
    duplicate_of    uuid references public.stories (story_id) on delete set null,  -- the merge flag
    embedding       extensions.vector(768),
    embedding_model text,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now(),
    check ((embedding is null) = (embedding_model is null))
);
create index stories_user_status on public.stories (user_id, status);
create index stories_embedding on public.stories using hnsw (embedding extensions.vector_cosine_ops);

-- Story suggestions from step 2.2 point 6, saved with the session
alter table public.sessions add column story_suggestions jsonb not null default '[]'::jsonb;

-- RLS: same four own-rows policies as the other tables
alter table public.stories enable row level security;
create policy "stories: read own" on public.stories for select to authenticated
    using ((select auth.uid()) = user_id);
create policy "stories: add own" on public.stories for insert to authenticated
    with check ((select auth.uid()) = user_id);
create policy "stories: change own" on public.stories for update to authenticated
    using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create policy "stories: delete own" on public.stories for delete to authenticated
    using ((select auth.uid()) = user_id);

-- Search: the closest stories to a question, for one user
create function public.match_stories(query_embedding extensions.vector(768), match_user_id uuid,
                                     match_count int default 3, approved_only boolean default true)
returns table (story_id uuid, title text, source_bullets text[], status text, similarity float)
language sql stable security invoker set search_path = ''
as $$
    select s.story_id, s.title, s.source_bullets, s.status,
           1 - (s.embedding operator(extensions.<=>) query_embedding) as similarity
    from public.stories s
    where s.user_id = match_user_id and s.embedding is not null
      and (not approved_only or s.status = 'approved')
    order by s.embedding operator(extensions.<=>) query_embedding
    limit match_count
$$;
-- execute only for logged-in users and the backend, not visitors
revoke execute on function public.match_stories(extensions.vector, uuid, int, boolean) from public, anon;
grant execute on function public.match_stories(extensions.vector, uuid, int, boolean) to authenticated, service_role;
