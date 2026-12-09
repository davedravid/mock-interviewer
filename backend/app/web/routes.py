"""The voice page and its WebSocket.

GET /       the page (static/index.html and its scripts)
WS  /ws     one interview, in JSON messages both ways

Page to server:
  {"type": "start", "form": {...}}         setup form, resume as base64
  {"type": "resume", "session_id": "..."}  pick up a saved session
  {"type": "answer", "text": "..."}        your answer, spoken or typed
  {"type": "transcribe", "audio": "...", "mime": "audio/wav", "browser_text": "...", "voiced_ms": 5200}
                                           your spoken answer: Whisper first, the browser's text as fallback
  {"type": "timing", ...}                  how long the last turn took
  {"type": "end"}                          end the interview now and get feedback on what you answered
  {"type": "stop"}                         save and stop, like /quit

Server to page:
  status, error, plan, turn (one line from either side), your_turn,
  transcript (the answer's text, its source and any fallback reason), finished, debrief, timing_summary, stopped

The graph and the grader are ordinary blocking code, so each call runs in a
worker thread (asyncio.to_thread) while the connection stays open.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from app.models import transcribe
from app.web import stt, timing
from app.web.session import SetupError, WebInterview, timed

log = logging.getLogger("mock_interviewer.web")

STATIC_DIR = Path(__file__).resolve().parent / "static"


def transcribe_fn():
    """The Whisper call. Tests swap this for a fake."""
    return transcribe
MAX_AUDIO_BYTES = 20_000_000
make_interview = WebInterview  # tests swap this for one with fake models

router = APIRouter()


@router.get("/")
def page() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


class _Link:
    """Sends to the page, from the event loop or from a worker thread."""

    def __init__(self, socket: WebSocket, loop: asyncio.AbstractEventLoop):
        self.socket, self.loop = socket, loop

    async def send(self, message: dict[str, Any]) -> None:
        await self.socket.send_json(message)

    async def send_all(self, messages: list[dict[str, Any]], **extra) -> None:
        for m in messages:
            await self.send({**m, **extra})

    def say_from_thread(self, *parts: Any) -> None:
        text = " ".join(str(p) for p in parts).strip("\n")
        if text:
            asyncio.run_coroutine_threadsafe(self.send({"type": "status", "text": text}), self.loop).result(10)


def _collector():
    lines: list[str] = []

    def say(*parts: Any) -> None:
        lines.append(" ".join(str(p) for p in parts))

    return lines, say


async def _finish(link: _Link, interview: WebInterview) -> None:
    await link.send({"type": "status", "text": "Interview finished. Saving and grading your answers..."})
    lines, say = _collector()
    try:
        graded = await asyncio.to_thread(interview.finish, say)
    except Exception as exc:  # noqa: BLE001  the page must always get an ending
        log.exception("finishing the session failed")
        lines.append(f"Finishing the session failed ({type(exc).__name__}). It is saved; grade it later with: "
                     f"uv run python -m app.cli grade {interview.session_id}")
        graded = False
    await link.send({"type": "debrief", "text": "\n".join(lines).strip("\n"), "graded": graded,
                     "report": getattr(interview, "report", None)})
    rows = timing.load(interview.session_id)
    await link.send({"type": "timing_summary", "lines": timing.summary_lines(rows), "summary": timing.summary(rows)})


async def _handle(link: _Link, interview: WebInterview, msg: dict[str, Any]) -> bool:
    """One message from the page. Returns False when the connection should close."""
    kind = msg.get("type")
    if kind in ("start", "resume"):
        if interview.config is not None:
            await link.send({"type": "error", "text": "This page already has a session. Reload to start another."})
            return True
        try:
            if kind == "start":
                await link.send({"type": "status", "text": "Setting up..."})
                events = await asyncio.to_thread(interview.start, msg.get("form") or {}, link.say_from_thread)
            else:
                events = await asyncio.to_thread(interview.resume, str(msg.get("session_id") or ""))
        except SetupError as exc:
            await link.send({"type": "error", "text": str(exc)})
            return True
        await link.send_all(events)
        if events[-1]["type"] == "finished":
            await _finish(link, interview)
        return True

    if kind == "answer":
        text = msg.get("text")
        if not isinstance(text, str):
            await link.send({"type": "error", "text": "An answer must be text."})
            return True
        try:
            events, ms = await asyncio.to_thread(timed, lambda: interview.answer(text))
        except SetupError as exc:
            await link.send({"type": "error", "text": str(exc)})
            return True
        await link.send_all(events, server_ms=ms)
        if events[-1]["type"] == "finished":
            await _finish(link, interview)
        return True

    if kind == "transcribe":
        try:
            audio = base64.b64decode(msg.get("audio") or "", validate=True)
        except (binascii.Error, ValueError):
            audio = b""
        if len(audio) > MAX_AUDIO_BYTES:
            await link.send({"type": "transcribe_failed", "reason": "the recording is too long"})
            return True
        mime = str(msg.get("mime"))
        ext = "wav" if "wav" in mime else "ogg" if "ogg" in mime else "mp4" if "mp4" in mime else "webm"
        browser_text = msg.get("browser_text") if isinstance(msg.get("browser_text"), str) else ""
        voiced = msg.get("voiced_ms")
        voiced_ms = float(voiced) if isinstance(voiced, (int, float)) and not isinstance(voiced, bool) else None
        prompt = stt.vocabulary(interview.values().get("setup")) if interview.config else ""
        result = await asyncio.to_thread(stt.answer_text, audio, f"answer.{ext}", browser_text, voiced_ms, prompt,
                                         transcribe_fn())
        if result.fallback and not result.text and result.fallback in ("limit", "error"):
            # Nothing to fall back on: the page switches this answer to typing.
            await link.send({"type": "transcribe_failed", "reason": stt.REASONS[result.fallback],
                             "detail": result.detail})
            return True
        await link.send(result.message())
        return True

    if kind == "timing":
        if interview.session_id:
            row = timing.record(interview.session_id, msg)
            await link.send({"type": "timing_saved", "row": row})
        return True

    if kind == "end":
        try:
            events = await asyncio.to_thread(interview.end_early)
        except SetupError as exc:
            await link.send({"type": "error", "text": str(exc)})
            return True
        await link.send_all(events)
        await _finish(link, interview)
        return True

    if kind == "stop":
        if interview.config is None:
            return False
        synced = await asyncio.to_thread(interview.stop)
        await link.send({"type": "stopped", "session_id": interview.session_id, "synced": synced})
        return False

    await link.send({"type": "error", "text": f"Unknown message type {kind!r}."})
    return True


@router.websocket("/ws")
async def interview_socket(socket: WebSocket) -> None:
    await socket.accept()
    link = _Link(socket, asyncio.get_running_loop())
    interview = make_interview()
    try:
        while True:
            msg = await socket.receive_json()
            if not isinstance(msg, dict) or not await _handle(link, interview, msg):
                break
    except WebSocketDisconnect:
        # Every answer is already saved; a closed tab loses nothing.
        if interview.session_id:
            log.info("page closed during session %s; continue with its id", interview.session_id)
        return
    await socket.close()
