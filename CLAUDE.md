# mock-interviewer

## Tooling rules

- Supabase CLI is a project dev dependency (`supabase` in package.json), not a global install. Run every Supabase command as `npx supabase ...` from this folder. Never install it globally or through Scoop.
- Never ask for API keys in chat. Keys go in `.env`, which the user fills in by hand.
- `.env`, `.env.*` and `.env.supabase` are secret and must never be committed or printed.
- Supabase project: ref `your-project-ref`, region ap-south-1. `.env` uses the new key types: `SUPABASE_PUBLISHABLE_KEY` (safe for the browser) and `SUPABASE_SECRET_KEY` (server only).
- Supabase returns 401 for the secret key on any request with a browser-like User-Agent (PowerShell Invoke-WebRequest sends "Mozilla/5.0" by default). Set a plain User-Agent when testing it from scripts.
