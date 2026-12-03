"""Talking to Supabase Postgres over its REST API (PostgREST).

The backend uses the secret key. That key skips Row Level Security, so the
database cannot protect one user's rows from another here. Every method in
this file therefore takes a user_id and filters by it: there is no way to
read or delete without one. Phase 6 adds real logins, where RLS takes over.

The key only ever goes into a request header. It is never printed, logged
or put in an error message.
"""

from __future__ import annotations

from typing import Any, Protocol

import httpx

from app.settings import env

TIMEOUT_SECONDS = 5.0

# Each table's key, used for upserts: writing the same row again updates it.
KEYS = {
    "users": ("user_id",),
    "resumes": ("user_id", "content_hash"),
    "sessions": ("session_id",),
    "turns": ("session_id", "turn_id"),
    "question_records": ("session_id", "question_id"),
    "skills": ("user_id", "skill"),
    "stories": ("story_id",),
    "grades": ("session_id", "question_id", "dimension"),
    "contests": ("contest_id",),
    "calibration_answers": ("user_id", "answer_id"),
    "human_scores": ("user_id", "answer_id", "judge"),
}
# Database functions the backend may call. Each one takes the user id.
RPCS = {"match_stories": "match_user_id"}
TABLES = tuple(KEYS)


class StoreError(RuntimeError):
    """Supabase could not be reached or refused the request. The message never holds the key."""


class Store(Protocol):
    def upsert(self, table: str, rows: list[dict[str, Any]]) -> None: ...

    def select(self, table: str, user_id: str, *, eq: dict[str, str] | None = None,
               order: str | None = None, limit: int | None = None) -> list[dict[str, Any]]: ...

    def count(self, table: str, user_id: str) -> int: ...

    def delete_user(self, user_id: str) -> None: ...

    def update(self, table: str, user_id: str, eq: dict[str, str], values: dict[str, Any]) -> None: ...

    def delete(self, table: str, user_id: str, eq: dict[str, str]) -> None: ...

    def rpc(self, name: str, user_id: str, args: dict[str, Any]) -> list[dict[str, Any]]: ...


class SupabaseStore:
    def __init__(self, url: str | None = None, key: str | None = None, *, client: httpx.Client | None = None):
        url = (url or env("SUPABASE_URL")).rstrip("/")
        key = key or env("SUPABASE_SECRET_KEY")
        if not url or not key:
            raise StoreError("SUPABASE_URL or SUPABASE_SECRET_KEY is empty in .env")
        self._base = f"{url}/rest/v1"
        self._headers = {"apikey": key, "Content-Type": "application/json"}
        self._client = client or httpx.Client(timeout=TIMEOUT_SECONDS)

    def __repr__(self) -> str:  # never show the key
        return f"SupabaseStore({self._base})"

    def _send(self, method: str, table: str, *, params=None, json=None, prefer: str | None = None) -> httpx.Response:
        if table not in KEYS and not (table.startswith("rpc/") and table[4:] in RPCS):
            raise StoreError(f"unknown table {table}")
        headers = dict(self._headers)
        if prefer:
            headers["Prefer"] = prefer
        try:
            r = self._client.request(method, f"{self._base}/{table}", params=params, json=json, headers=headers)
        except httpx.HTTPError as exc:
            raise StoreError(f"cannot reach Supabase ({type(exc).__name__})") from None
        if r.status_code >= 400:
            detail = ""
            try:
                detail = r.json().get("message", "")
            except Exception:  # noqa: BLE001
                pass
            raise StoreError(f"Supabase said {r.status_code} {r.reason_phrase}" + (f": {detail}" if detail else ""))
        return r

    def upsert(self, table: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        if any(not r.get("user_id") for r in rows):
            raise StoreError(f"a {table} row has no user_id")
        self._send("POST", table, params={"on_conflict": ",".join(KEYS[table])}, json=rows,
                   prefer="resolution=merge-duplicates,return=minimal")

    def select(self, table, user_id, *, eq=None, order=None, limit=None, columns="*"):
        params = {"select": columns, "user_id": f"eq.{user_id}"}
        params.update({k: f"eq.{v}" for k, v in (eq or {}).items()})
        if order:
            params["order"] = order
        if limit:
            params["limit"] = str(limit)
        return self._send("GET", table, params=params).json()

    def count(self, table, user_id):
        r = self._send("HEAD", table, params={"select": "user_id", "user_id": f"eq.{user_id}"}, prefer="count=exact")
        total = r.headers.get("content-range", "*/0").rsplit("/", 1)[-1]
        return int(total) if total.isdigit() else 0

    def delete_user(self, user_id):
        # Every other table points at users with "on delete cascade",
        # so this one delete removes all of the user's rows.
        self._send("DELETE", "users", params={"user_id": f"eq.{user_id}"}, prefer="return=minimal")


    def update(self, table, user_id, eq, values):
        params = {"user_id": f"eq.{user_id}", **{k: f"eq.{v}" for k, v in eq.items()}}
        self._send("PATCH", table, params=params, json=values, prefer="return=minimal")

    def delete(self, table, user_id, eq):
        if not eq:
            raise StoreError("delete needs a filter besides the user id; use delete_user for everything")
        params = {"user_id": f"eq.{user_id}", **{k: f"eq.{v}" for k, v in eq.items()}}
        self._send("DELETE", table, params=params, prefer="return=minimal")

    def rpc(self, name, user_id, args):
        if name not in RPCS:
            raise StoreError(f"unknown function {name}")
        return self._send("POST", f"rpc/{name}", json={**args, RPCS[name]: user_id}).json()


def local_user_id() -> str:
    user_id = env("LOCAL_USER_ID")
    if not user_id:
        raise StoreError("LOCAL_USER_ID is empty in .env")
    return user_id
