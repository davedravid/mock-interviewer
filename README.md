# Mock Interviewer

A voice mock interviewer for product manager interviews. It plans a round from your resume and the job post, asks real follow-up questions when an answer is thin, then grades every answer with quotes from what you said. It remembers your weak skills and your career stories between sessions.

Everything runs on free model tiers. There is no hosted version: this repo is the showcase, and you can run it yourself.

> **Demo video:** coming soon.

## A session, start to finish

All screenshots use a made-up candidate, Priya Menon, with a made-up resume and job post. No real person's data is shown.

**1. Setup.** Name the company, role and round, add a resume and the job post, pick Standard or Tough and choose an interviewer.

![Setup screen](docs/screenshots/01-setup.png)

**2. The interview, with a live transcript.** The interviewer speaks each question. You answer out loud or type. The transcript drawer shows every turn as it happens.

![Interview in progress with the transcript open](docs/screenshots/02-live-transcript.png)

**3. A follow-up.** After each answer a fast model decides what happens next. A thin answer gets one focused follow-up, here asking how the candidate would measure the idea they just gave.

![A follow-up question](docs/screenshots/03-follow-up.png)

**4. The debrief.** Each answer is scored on five skills. Every score carries a quote from the answer, and code checks that the quote really appears in the transcript.

![Debrief with skill scores and quotes](docs/screenshots/04-debrief.png)

**5. The story bank.** Career stories are drafted from the resume. Each one cites the resume lines it came from and lists what is missing. Drafts are never used until the candidate approves them.

![Story bank drafts in the terminal](docs/screenshots/05-story-bank.png)

**6. The evals.** A fixed eval suite runs before any prompt or model change is committed.

![Eval run output](docs/screenshots/06-evals.png)

## How it works

```mermaid
flowchart LR
    B["Browser<br/>voice page"] <-- WebSocket --> API["FastAPI"]
    CLI["Terminal CLI"] --> G
    API --> G["LangGraph session"]
    G --> P["Planner<br/>resume, job post, bank"]
    G --> I["Interview loop<br/>triage and follow-ups"]
    G --> GR["Grader and debrief"]
    P & I & GR --> M["Model router<br/>Groq, Gemini, OpenRouter, Ollama"]
    G <--> DB[("Supabase<br/>Postgres, pgvector")]
    G <--> CK[("SQLite<br/>checkpoints")]
    W["Groq Whisper"] --- API
```

The slow, careful work happens before and after the interview. During the interview each turn is one small model call, which keeps the voice responsive.

**The interview loop**

```mermaid
flowchart TD
    A["Plan the round<br/>bank, resume and job post questions"] --> Q["Ask the question<br/>word for word, from code"]
    Q --> ANS["Candidate answers"]
    ANS --> T{"Triage"}
    T -- "vague or missing a point" --> F["One follow-up<br/>on the gap"]
    T -- "complete, time left" --> C["One pushback"]
    T -- "unclear question" --> CL["Clarify"]
    T -- "skip, off topic, empty" --> FX["Fixed line from code"]
    F --> ANS
    C --> ANS
    CL --> ANS
    FX --> NX
    T -- "done with this question" --> NX{"More questions?"}
    NX -- yes --> Q
    NX -- no --> GR["Grade every answer<br/>quotes checked in code"]
    GR --> MEM["Update skills and story use"]
```

Each answer resumes the graph from a SQLite checkpoint, so a crash or a closed tab can be continued later.

## Key decisions

These come from the decisions log in [docs/PLAN.md](docs/PLAN.md), which has the full list.

1. **The question is read word for word from code.** The planner picks questions from a written bank by id and never rewrites them. Each question has its own rubric, and a reworded question would no longer match it.
2. **Only follow-ups come from a model.** Transitions, re-asks, skips and the wrap-up are fixed lines. Fixed lines cost nothing and can never praise, grade or hint.
3. **Every model line passes a guard.** No praise, no scores, no hints, one ask per line. A line that fails gets one retry, then a fixed neutral line. The candidate must never hear a grade mid interview.
4. **Triage runs on its own fast model, with small prompts.** Every call sends only the question, its rubric, the last few turns and a capped answer, and stays under 2,500 input tokens. This keeps turns fast and inside free tier limits.
5. **Facts are checked in code, not trusted.** Questions from the resume must cite a resume line, and every number and name must appear in that line or its job heading. The same check applies to drafted stories and to grader quotes. Facts true elsewhere in the resume were being stitched into the wrong story.
6. **The human approves stories.** Drafted stories are never searched or suggested until the candidate approves them, because approving is a judgement about their own career.
7. **Fallbacks only on temporary errors.** A busy or rate-limited provider falls through to the next one. A bad key or a broken request stops at once, so the real problem is not hidden. The embedding model never falls back, since a different model would silently break search.
8. **Evals gate every prompt change.** A drop of more than 5 points on any eval blocks the commit, and the before and after scores go in the commit message.

## Eval results

From the run on 10 Dec 2026 (`20261210-044835`). Every case was written for the eval. None of them is a real session answer.

| Eval | Result | What it means |
| --- | --- | --- |
| Triage labels | 95.7% (44 of 46) | How often the fast model files an answer correctly as complete, vague, off topic, a skip and so on. Both misses were abuse filed as off topic, which leads to the same response. |
| Follow-ups | 91.7% of 24 | A judge model checks that each follow-up goes after the real gap and asks one thing. One missed the gap and one asked two things. |
| Judge check | 100% of 14 lines | The judge itself is tested on lines with a known right answer, including a known two-ask line it must catch. |
| Warm but neutral tone | 100% of 24 | No follow-up praised or graded the answer, and every one opened by acknowledging it. |
| Grader against human judges | Not measured yet | The calibration kit is built (20 answers, a scoring guide and score sheets). The goal is within 1 point of the human average on 80% of scores. |
| Your agreement with the judge | Not measured yet | Each run writes 5 follow-ups for a hand spot check. |
| Voice timing | Not measured yet | Targets are first sound under 0.5 s and the next question under 2 s, as medians. |

One caveat: Gemini was at its daily limit during this run, so the judge was OpenRouter Nemotron. Runs are best compared when the same model judged them.

## Tech stack

| Part | Tools |
| --- | --- |
| Agent | LangGraph with a SQLite checkpointer, LangSmith for traces |
| Models | Groq (interviewer, triage, Whisper), Gemini (planner, grader), OpenRouter free models (fallback and second grader), Ollama `llama3.2` (last fallback) |
| Search | Ollama `nomic-embed-text` embeddings, Supabase pgvector |
| Backend | Python 3.11, FastAPI, one WebSocket, httpx |
| Data | Supabase Postgres with row level security |
| Voice | Browser speech recognition for live text, Groq Whisper for the final transcript, browser voices |
| Front end | Plain HTML, CSS and JavaScript served by FastAPI |
| Research | Tavily for company facts |
| Quality | pytest (1,239 tests), Node test runner, a custom eval suite |

All model names live in one file, [backend/app/models.py](backend/app/models.py), and a test enforces it.

## Run it yourself

You need Python 3.11 with [uv](https://docs.astral.sh/uv/), Node.js, [Ollama](https://ollama.com/) and free accounts on Groq, Gemini, OpenRouter, Supabase and Tavily. LangSmith is optional.

1. Copy `.env.example` to `.env` and fill in your keys. Set `LOCAL_USER_ID` to any random UUID.
2. Pull the local models:
   ```
   ollama pull llama3.2
   ollama pull nomic-embed-text
   ```
3. Create the tables in your own Supabase project:
   ```
   npm install
   npx supabase link --project-ref <your-project-ref>
   npx supabase db push
   ```
4. Install and check every provider:
   ```
   cd backend
   uv sync
   uv run python scripts/check_providers.py
   ```
5. Start the voice page and open http://localhost:8000 in Chrome or Edge:
   ```
   uv run python -m app.cli web --port 8000
   ```

Other useful commands, all from `backend/`:

```
uv run python -m app.cli interview --help     # the same interview in the terminal
uv run python -m app.cli stories build --resume path/to/resume.pdf
uv run python -m app.cli stories review       # approve drafts
uv run python -m app.cli evals run
uv run pytest
```

## Known limitations

- **One user only.** There are no logins yet. Every row carries `LOCAL_USER_ID`, and row level security is ready for real logins later.
- **Free tiers run out.** Gemini, OpenRouter and Groq each have daily limits. When they are used up, calls fall back to slower or weaker models, and long jobs like story building can fall all the way to the local model.
- **Resume text reaches LangSmith traces** when tracing is on. That is fine for one user. It must be masked before anyone else uses the app.
- **Voice is tested lightly.** Speech recognition, pauses and barge-in have been tried on one machine. Most testing was typed.
- **Product manager rounds only.** The question bank covers PM roles. Other roles need new bank files.
- **Known bugs** seen in the screenshots above:
  - The debrief summary line and the skill bars can disagree by a few tenths, when a low-confidence score is left out of one but not the other.
  - The "Practise this one next" card can end with "A stronger answer: no matching story."
  - When a resume has an all-caps section heading like "EXPERIENCE" right above the first job, story drafts copy it into the job heading.

## What is next

- Score the calibration set with human judges and publish how closely the grader agrees.
- Measure voice timing as medians on a real microphone.
- Move the calibration set and eval runs into LangSmith datasets and experiments.
- Fix the three bugs above.
- Answer the candidate's own questions at wrap-up from the company research, instead of only noting them.

## License

[MIT](LICENSE)
