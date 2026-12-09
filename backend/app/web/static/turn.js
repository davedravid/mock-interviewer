// The rules for a spoken turn, kept apart from the page so Node can test them
// (backend/tests/js/turn.test.js). No browser APIs in here.
(function (root) {
  "use strict";

  // Real conversations have pauses of 2 to 3 seconds mid-answer, so the waits are generous.
  // Any sound from the mic (an "umm", a breath) resets the clock in app.js.
  const SILENCE_MS = 3000;       // a finished-sounding answer ends after this much quiet
  const LONG_SILENCE_MS = 5000;  // ...but an unfinished one, or a very short one, gets this long
  const NO_TEXT_SILENCE_MS = 3500; // recording for Whisper: no text to judge yet
  const MIN_WORDS = 8;
  // Words people pause after mid-sentence: "we cut scope because ... "
  const TRAILING = new Set([
    "and", "so", "but", "because", "or", "the", "a", "an", "to", "of", "um", "uh", "er", "erm", "hmm",
    "like", "which", "that", "with", "for", "if", "then", "when", "is", "was", "were", "are", "my", "our",
    "i", "we", "it", "in", "on", "at", "by", "from", "as", "also", "basically", "actually",
  ]);

  function words(text) {
    return (text || "").trim().split(/\s+/).filter(Boolean);
  }

  // How long a silence ends the turn, given what has been said so far.
  function silenceNeeded(text) {
    if (text === null || text === undefined) return NO_TEXT_SILENCE_MS;
    const w = words(text);
    if (w.length < MIN_WORDS) return LONG_SILENCE_MS;
    if (/[,;:\-–—]$/.test(text.trim())) return LONG_SILENCE_MS;
    const last = w[w.length - 1].toLowerCase().replace(/[^a-z']/g, "");
    return TRAILING.has(last) ? LONG_SILENCE_MS : SILENCE_MS;
  }

  // text: what was heard so far (null while recording for Whisper).
  function shouldEndTurn({ text, silentForMs, holding, heardSomething }) {
    if (holding) return false;
    if (text === null || text === undefined) {
      if (!heardSomething) return false;
    } else if (!words(text).length) {
      return false;
    }
    return silentForMs >= silenceNeeded(text);
  }

  // How full the pause meter is: 0 while you talk, 1 when the turn ends.
  function pauseProgress({ text, silentForMs, holding }) {
    if (holding || silentForMs <= 0) return 0;
    if (text !== null && text !== undefined && !words(text).length) return 0;
    return Math.min(1, silentForMs / silenceNeeded(text));
  }

  // Sentence by sentence, so the first one plays while the rest wait.
  function splitSentences(text) {
    const parts = (text || "").replace(/\s+/g, " ").trim().split(/(?<=[.!?])\s+(?=[A-Z0-9"'“(])/);
    const out = [];
    for (const p of parts) {
      if (!p) continue;
      // A tiny piece like "Okay." rides with the next sentence.
      if (out.length && words(out[out.length - 1]).length < 3) out[out.length - 1] += " " + p;
      else out.push(p);
    }
    return out;
  }

  function norm(w) {
    return w.toLowerCase().replace(/[^a-z0-9']/g, "");
  }

  // While the interviewer talks: is what the mic heard you, or the interviewer's own voice coming back?
  function isBargeIn(heard, interviewerText) {
    const w = words(heard).map(norm).filter(Boolean);
    if (w.length < 2) return false;
    const said = new Set(words(interviewerText).map(norm));
    const echo = w.filter((x) => said.has(x)).length;
    return echo / w.length < 0.6;
  }

  // The gaps for the timing log, from moments on the page clock (ms). Missing moments give missing gaps.
  function gaps(m) {
    const d = (a, b) => (m[a] !== undefined && m[b] !== undefined ? Math.max(0, Math.round(m[b] - m[a])) : undefined);
    const out = {
      wait: d("speech_end", "turn_end"),
      to_text: d("turn_end", "text_ready"),
      reply: d("text_ready", "reply_ready"),
      to_audio: d("reply_ready", "first_audio"),
      total: d("speech_end", "first_audio"),
    };
    for (const k of Object.keys(out)) if (out[k] === undefined) delete out[k];
    return out;
  }

  const api = { SILENCE_MS, LONG_SILENCE_MS, NO_TEXT_SILENCE_MS, MIN_WORDS, silenceNeeded, shouldEndTurn, pauseProgress,
    splitSentences, isBargeIn, gaps, words };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.Turn = api;
})(typeof window !== "undefined" ? window : globalThis);
