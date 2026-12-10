# mock-interviewer

## Goal

A mock interviewer agent. It interviews a candidate (text first, voice later), asks follow-ups, grades answers with a separate grader and remembers the candidate across sessions. The owner is a PM learning how agents work, so every change gets explained in plain language.

## Current phase: 4

Voice: a plain HTML and JS page served by FastAPI, over a WebSocket, using the interview graph and grader unchanged. The UI (Phase 5) comes after this.

The full plan is in docs/PLAN.md, the single source of truth. Read it for context; build only the current step.

## Phase plan

0. Setup: skeleton, providers with fallbacks, LangSmith tracing, health check
1. Text interviewer: session setup, company research with Tavily, question bank and round planner, the LangGraph interview loop (ask, wait with interrupt, triage, follow up / clarify / move on / wrap up), checkpointer, CLI
2. Memory and story bank: Supabase tables with RLS, pgvector, Ollama embeddings, story bank from resume, memory summary feeds the planner
3. Grader and evals: separate grader with quoted evidence, debrief, contest a score, human calibration set, LangSmith eval suite
4. Voice: latency measurement, browser speech recognition with Groq Whisper fallback, browser TTS, streaming, barge-in, latency tricks
5. UI: the five-screen voice page, plain HTML, CSS and JS served by FastAPI (done in step 4.1)
6. Showcase repo: clean history, README with screenshots, diagrams and eval results, MIT license. Nothing is hosted.

## Working rules

- Plan before building. Propose the plan and wait for a go before writing code.
- Explain every change in plain language: what it is, why it is there, what it does.
- Secrets live only in `.env`. Never in code, commits, logs, chat or any other file. `.env.example` lists the key names with empty values.
- Never ask for API keys in chat. The owner pastes keys into `.env` by hand.
- Model names live only in `backend/app/models.py`. Everything else asks for a role (interviewer, planner, triage, grader, second_grader, eval_judge, embedder, transcriber), never a model.
- Any prompt change (triage, interviewer, grader or the eval judge) or a model change in a role is followed by `uv run python -m app.cli evals run` before it is committed. The run is compared with the last saved run; if any eval score drops more than 5 points, the change is blocked: fix it or revert it. Say the before and after scores in the commit message.
- The embedder has no fallback. Vectors from different embedding models cannot be mixed, so changing it is a deliberate migration.
- Do not build ahead of the current phase.
- `docs/PLAN.md` is the single source of truth for the plan. At the end of every step, in the same commit as the step: update its progress table (step, status, commit), add any new decision with its reason to the decisions log, and adjust later steps if something we learned changes them.

## Layout

- `backend/`: Python app managed with uv. Run things with `uv run ...` from `backend/`.
  - `app/models.py`: roles, providers and fallback order
  - `app/main.py`: FastAPI app
  - `scripts/check_providers.py`: pings every provider and model
  - `tests/`: pytest
- `.env` at the repo root, loaded by the backend.

## Tooling rules

- Supabase CLI is a project dev dependency (`supabase` in package.json), not a global install. Run every Supabase command as `npx supabase ...` from the repo root. Never install it globally or through Scoop.
- `.env` and every `.env.*` file except `.env.example` are secret and must never be committed or printed.
- Changes to the hosted Supabase database (migrations, deletes, anything that alters schema or data) need the owner's explicit approval in chat for that specific change. Never skip the Supabase CLI confirmation (`--yes`) without that approval; a general "go" on a plan does not count.
- Supabase project: ref `your-project-ref`, region ap-south-1. `.env` uses the new key types: `SUPABASE_PUBLISHABLE_KEY` (safe for the browser) and `SUPABASE_SECRET_KEY` (server only).
- LangSmith account is in the APAC region. `LANGSMITH_ENDPOINT=https://apac.api.smith.langchain.com` must be set, or every LangSmith call gets 403 Forbidden, the same answer as an invalid key.
- Groq free tier limits are per model: `openai/gpt-oss-120b` (interviewer) and `qwen/qwen3.8-27b` (planner) each get 8,000 tokens per minute (input plus output). Keep prompts small, and do not put the interviewer's Groq model in other roles' fallback lists. The token pacer in `models.py` enforces these limits; keep `MODEL_SETTINGS` in step with the real limits (Groq sends them in its `x-ratelimit-limit-tokens` header).
- Supabase returns 401 for the secret key on any request with a browser-like User-Agent (PowerShell Invoke-WebRequest sends "Mozilla/5.0" by default). Set a plain User-Agent when testing it from scripts.
