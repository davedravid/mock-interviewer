"""Where the time goes in one voice turn.

The page measures five moments on its own clock (milliseconds):
  speech_end   you stopped making sound
  turn_end     the page decided your turn is over (silence, or "I'm done")
  text_ready   your words are text (right away with the browser's recognition,
               after an upload with Whisper)
  reply_ready  the interviewer's next line arrived from the server
  first_audio  the first sentence started playing

From those it sends these gaps, plus the server's own time for the graph:
  wait     speech_end -> turn_end   the silence we wait for before ending your turn
  to_text  turn_end   -> text_ready
  reply    text_ready -> reply_ready (network plus triage plus the interviewer)
  to_audio reply_ready -> first_audio
  total    speech_end -> first_audio  what it feels like
  server   time the graph took on the server, inside "reply"

Every turn is one JSON line in backend/.cache/timings/<session id>.jsonl
(gitignored). The page shows the median and 90th percentile at the end.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

log = logging.getLogger("mock_interviewer.timing")

TIMING_DIR = Path(__file__).resolve().parents[2] / ".cache" / "timings"
GAPS = ("wait", "to_text", "reply", "to_audio", "total", "server")
GAP_NAMES = {"wait": "silence wait", "to_text": "speech to text", "reply": "reply from the server",
             "to_audio": "reply to first sound", "total": "you stop to first sound", "server": "graph on the server"}


def clean(row: dict[str, Any]) -> dict[str, Any]:
    """Only known gaps, as whole milliseconds from 0 to 10 minutes; anything else is dropped."""
    out: dict[str, Any] = {}
    for k in GAPS:
        v = row.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 <= v <= 600_000:
            out[k] = round(v)
    for k in ("turn_id", "mode"):
        if isinstance(row.get(k), str):
            out[k] = row[k][:40]
    # Where the answer's text came from, and why Whisper was not used (only known values).
    if row.get("source") in ("whisper", "browser", "none", "typed"):
        out["source"] = row["source"]
    if row.get("fallback") in ("silence", "limit", "error", "invented", "mismatch"):
        out["fallback"] = row["fallback"]
    return out


def record(session_id: str, row: dict[str, Any], folder: Path | None = None) -> dict[str, Any]:
    folder = folder or TIMING_DIR
    row = clean(row)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f"{session_id}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    log.info("turn timing %s", " ".join(f"{k}={row[k]}ms" for k in GAPS if k in row))
    return row


def load(session_id: str, folder: Path | None = None) -> list[dict[str, Any]]:
    path = (folder or TIMING_DIR) / f"{session_id}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile: p=50 is the median, p=90 the value 9 in 10 turns stay under."""
    s = sorted(values)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]


def summary(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    out = {}
    for k in GAPS:
        vals = [r[k] for r in rows if k in r]
        if vals:
            out[k] = {"turns": len(vals), "median": percentile(vals, 50), "p90": percentile(vals, 90)}
    return out


def summary_lines(rows: list[dict[str, Any]]) -> list[str]:
    s = summary(rows)
    if not s:
        return ["No voice turns were timed."]
    lines = [f"Timing over {max(v['turns'] for v in s.values())} turns (median, 90th percentile):"]
    for k in GAPS:
        if k in s:
            lines.append(f"  {GAP_NAMES[k]}: {s[k]['median'] / 1000:.2f} s, {s[k]['p90'] / 1000:.2f} s")
    spoken = [r for r in rows if r.get("source") in ("whisper", "browser", "none")]
    if spoken:
        fell = [r for r in spoken if r.get("fallback")]
        why = ", ".join(f"{n} {k}" for k, n in sorted(_count(r["fallback"] for r in fell).items()))
        lines.append(f"  Whisper text used for {len(spoken) - len(fell)} of {len(spoken)} spoken answers"
                     + (f" (browser text for the rest: {why})" if fell else ""))
    return lines


def _count(items) -> dict[str, int]:
    out: dict[str, int] = {}
    for i in items:
        out[i] = out.get(i, 0) + 1
    return out
