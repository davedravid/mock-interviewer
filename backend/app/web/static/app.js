// The voice page. One WebSocket to the server; the server runs the interview graph.
// Speech to text: the browser's recognition (en-IN). If it is missing or fails, record audio
// and send it to Groq Whisper through the server. If the mic itself fails, typing.
(function () {
  "use strict";
  const T = window.Turn;
  const $ = (id) => document.getElementById(id);
  const now = () => performance.now();
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const TICK_MS = 100;
  const LEVEL_THRESHOLD = 0.02; // mic loudness that counts as sound (0 to 1)
  const BARGE_LEVEL_MS = 400;   // sound this long while the interviewer talks counts as you (recording mode)

  const S = {
    ws: null,
    sessionId: null,
    mode: "speech",        // "speech" (browser), "record" (Whisper) or "type"
    phase: "idle",         // idle | answering | sending | waiting | speaking | finished
    pendingTurn: null,     // the your_turn message we owe an answer to
    rec: null, recOn: false, resultsBase: 0, results: [],
    stream: null, analyser: null, levelBuf: null, lastSound: 0, loudSince: 0,
    recorder: null, chunks: [],
    holding: false, lastActivity: 0, heardSomething: false,
    queue: [], speakingText: "", voice: null,
    marks: {}, lastTurnId: null, serverMs: undefined, firstAudioSeen: false, timer: null,
  };

  // --- small page helpers ----------------------------------------------------------------

  function status(text) {
    const el = $("status");
    el.textContent += (el.textContent ? "\n" : "") + text;
    el.scrollTop = el.scrollHeight;
  }
  function notice(text) {
    $("notice").textContent = text;
    $("notice").hidden = !text;
  }
  function micState(text, on) {
    $("mic-state").textContent = text;
    $("mic-state").classList.toggle("on", !!on);
  }
  function addLine(speaker, text) {
    const div = document.createElement("div");
    div.className = "line " + speaker;
    div.innerHTML = "<b>" + (speaker === "interviewer" ? "Interviewer" : "You") + "</b>";
    div.appendChild(document.createTextNode(text));
    $("transcript").appendChild(div);
    div.scrollIntoView({ block: "end" });
    return div;
  }
  function liveLine(text) {
    let el = $("live-line");
    if (!text) { if (el) el.remove(); return; }
    if (!el) { el = addLine("candidate", ""); el.id = "live-line"; el.classList.add("live"); }
    el.lastChild.textContent = text;
    el.scrollIntoView({ block: "end" });
  }
  function send(msg) {
    if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send(JSON.stringify(msg));
  }
  function setAnswering(on) {
    $("done").disabled = !on || S.mode === "type";
    $("hold").disabled = !on || S.mode === "type";
    $("send").disabled = !on;
  }

  // --- the connection --------------------------------------------------------------------

  function connect(first) {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    S.ws = new WebSocket(proto + "://" + location.host + "/ws");
    S.ws.onopen = () => send(first);
    S.ws.onmessage = (e) => onMessage(JSON.parse(e.data));
    S.ws.onclose = () => {
      if (S.phase !== "finished" && S.phase !== "stopped") {
        notice("The connection closed. Your answers are saved" + (S.sessionId ? "; continue with session id " + S.sessionId : "") + ".");
        stopListening();
      }
    };
  }

  function onMessage(m) {
    switch (m.type) {
      case "status": status(m.text); break;
      case "error":
        notice(m.text);
        if (!S.sessionId) { $("setup").hidden = false; $("live").hidden = true; $("start").disabled = false; }
        else if (S.phase === "sending" || S.phase === "waiting") beginAnswer();
        break;
      case "plan":
        S.sessionId = m.session_id;
        $("plan").hidden = false;
        $("plan").querySelector("pre").textContent = m.text;
        status("Session " + m.session_id);
        break;
      case "turn": onTurn(m); break;
      case "your_turn": onYourTurn(m); break;
      case "transcript": onWhisperText(m.text); break;
      case "transcribe_failed":
        notice("Whisper could not transcribe that (" + m.reason + "). Type this answer instead.");
        switchMode("type");
        beginAnswer();
        break;
      case "finished":
        S.phase = "finished";
        setAnswering(false);
        afterSpeech(() => stopListening());
        break;
      case "debrief":
        $("end").hidden = false;
        $("debrief").textContent = m.text;
        break;
      case "timing_summary":
        $("timing").textContent = m.lines.join("\n");
        $("end").scrollIntoView();
        break;
      case "stopped":
        S.phase = "stopped";
        stopListening();
        notice("Saved" + (m.synced ? " to Supabase and locally" : " locally (run sync later)") +
          ". Continue later with session id " + m.session_id + ".");
        break;
    }
  }

  function onTurn(m) {
    if (m.speaker === "candidate") {
      liveLine("");
      addLine("candidate", m.text);
      return;
    }
    if (S.marks.text_ready !== undefined && S.marks.reply_ready === undefined) S.marks.reply_ready = now();
    if (m.server_ms !== undefined) S.serverMs = m.server_ms;
    S.lastTurnId = m.turn_id;
    addLine("interviewer", m.text);
    speak(m.text);
  }

  function onYourTurn(m) {
    S.pendingTurn = m;
    if (m.server_ms !== undefined) S.serverMs = m.server_ms;
    if (m.kind === "confirm_company") {
      $("confirm-prompt").textContent = m.prompt;
      $("confirm").hidden = false;
      speak(m.prompt);
      return;
    }
    // Barge-in is possible from here: listening starts now, answering when the voice ends or you talk over it.
    S.phase = S.queue.length || speechSynthesis.speaking ? "speaking" : "answering";
    if (S.phase === "answering") beginAnswer();
    else listen();
    if (!$("voice-on").checked || S.mode === "type") maybeSendTiming();
  }

  // --- text to speech --------------------------------------------------------------------

  function pickVoice() {
    const voices = speechSynthesis.getVoices();
    const pref = ["en-IN", "en-GB", "en-US"];
    for (const lang of pref) {
      const natural = voices.find((v) => v.lang === lang && /natural|online/i.test(v.name));
      if (natural) return natural;
      const any = voices.find((v) => v.lang === lang);
      if (any) return any;
    }
    return voices.find((v) => /^en/i.test(v.lang)) || null;
  }

  function speak(text) {
    if (!$("voice-on").checked || !("speechSynthesis" in window)) return;
    S.voice = S.voice || pickVoice();
    S.speakingText = text;
    for (const sentence of T.splitSentences(text)) {
      const u = new SpeechSynthesisUtterance(sentence);
      if (S.voice) { u.voice = S.voice; u.lang = S.voice.lang; } else u.lang = "en-IN";
      u.rate = 1.02;
      u.onstart = () => {
        if (!S.firstAudioSeen && S.marks.reply_ready !== undefined) {
          S.firstAudioSeen = true;
          S.marks.first_audio = now();
          maybeSendTiming();
        }
      };
      u.onend = u.onerror = () => {
        S.queue.shift();
        if (!S.queue.length) onSpeechDone();
      };
      S.queue.push(u);
      speechSynthesis.speak(u);
    }
    if (S.phase === "answering") S.phase = "speaking";
  }

  function stopSpeaking() {
    S.queue = [];
    speechSynthesis.cancel();
  }

  const afterSpeechCallbacks = [];
  function afterSpeech(fn) {
    if (!S.queue.length && !speechSynthesis.speaking) fn();
    else afterSpeechCallbacks.push(fn);
  }
  function onSpeechDone() {
    S.speakingText = "";
    while (afterSpeechCallbacks.length) afterSpeechCallbacks.shift()();
    if (S.phase === "speaking" && S.pendingTurn && S.pendingTurn.kind !== "confirm_company") beginAnswer();
  }

  // --- listening -------------------------------------------------------------------------

  async function openMic() {
    if (S.stream) return true;
    try {
      S.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch (e) {
      notice("The microphone is blocked or missing (" + e.name + "), so this session uses typing.");
      switchMode("type");
      return false;
    }
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const src = ctx.createMediaStreamSource(S.stream);
    S.analyser = ctx.createAnalyser();
    S.analyser.fftSize = 1024;
    S.levelBuf = new Float32Array(S.analyser.fftSize);
    src.connect(S.analyser);
    return true;
  }

  function level() {
    if (!S.analyser) return 0;
    S.analyser.getFloatTimeDomainData(S.levelBuf);
    let sum = 0;
    for (const v of S.levelBuf) sum += v * v;
    return Math.sqrt(sum / S.levelBuf.length);
  }

  function startRecognition() {
    if (S.recOn) return;
    if (!S.rec) {
      S.rec = new SR();
      S.rec.lang = "en-IN";
      S.rec.continuous = true;
      S.rec.interimResults = true;
      S.rec.onresult = onResult;
      S.rec.onerror = onRecError;
      S.rec.onend = () => {
        S.recOn = false;
        S.results = [];
        S.resultsBase = 0;
        // Chrome stops on its own after a while; keep it going while the interview needs it.
        if (S.mode === "speech" && ["answering", "speaking"].includes(S.phase)) setTimeout(startRecognition, 50);
      };
    }
    try { S.rec.start(); S.recOn = true; } catch (e) { /* already started */ }
  }

  function onRecError(e) {
    if (e.error === "no-speech" || e.error === "aborted") return;
    if (e.error === "not-allowed" || e.error === "audio-capture") {
      notice("The microphone is blocked (" + e.error + "), so this session uses typing.");
      switchMode("type");
    } else {
      notice("The browser's speech recognition failed (" + e.error + "). Switching to recording with Whisper.");
      switchMode(window.MediaRecorder ? "record" : "type");
    }
    if (S.phase === "answering") beginAnswer();
  }

  function heardText() {
    let text = "";
    for (let i = S.resultsBase; i < S.results.length; i++) text += S.results[i] + " ";
    return text.replace(/\s+/g, " ").trim();
  }

  function onResult(e) {
    for (let i = e.resultIndex; i < e.results.length; i++) S.results[i] = e.results[i][0].transcript;
    S.results.length = e.results.length;
    if (S.phase === "speaking") {
      const heard = heardText();
      if (T.isBargeIn(heard, S.speakingText)) {
        stopSpeaking();
        status("You started talking, so the interviewer stopped.");
        S.resultsBase = Math.max(0, e.results.length - 1); // keep what you just said
        startAnswerClock();
        S.phase = "answering";
        setAnswering(true);
        micState("Listening", true);
      } else {
        S.resultsBase = S.results.length; // the interviewer's own voice: ignore it
      }
      return;
    }
    if (S.phase !== "answering") return;
    S.lastActivity = now();
    S.marks.speech_end = S.lastActivity;
    S.heardSomething = true;
    liveLine(heardText());
  }

  async function listen() {
    if (S.mode === "type") return;
    if (!(await openMic())) return;
    if (S.mode === "speech") startRecognition();
    tickOn();
  }

  function startAnswerClock() {
    S.marks = {};
    S.firstAudioSeen = false;
    S.serverMs = undefined;
    S.lastActivity = now();
    S.heardSomething = false;
  }

  async function beginAnswer() {
    if (!S.pendingTurn || S.phase === "finished") return;
    S.phase = "answering";
    startAnswerClock();
    setAnswering(true);
    if (S.mode === "type") {
      micState("Typing", false);
      $("typed").focus();
      return;
    }
    if (!(await openMic())) { beginAnswer(); return; }
    if (S.mode === "speech") {
      S.resultsBase = S.results.length;
      startRecognition();
    } else {
      S.chunks = [];
      S.recorder = new MediaRecorder(S.stream);
      S.recorder.ondataavailable = (ev) => ev.data.size && S.chunks.push(ev.data);
      S.recorder.start();
    }
    micState(S.mode === "speech" ? "Listening" : "Recording", true);
    tickOn();
  }

  function tickOn() {
    if (!S.timer) S.timer = setInterval(tick, TICK_MS);
  }

  function tick() {
    const t = now();
    const loud = level() > LEVEL_THRESHOLD;
    if (S.mode === "record") {
      if (S.phase === "speaking") {
        // You talking over the interviewer: sustained sound, not a blip.
        if (loud) { S.loudSince = S.loudSince || t; } else S.loudSince = 0;
        if (S.loudSince && t - S.loudSince > BARGE_LEVEL_MS) {
          S.loudSince = 0;
          stopSpeaking();
          status("You started talking, so the interviewer stopped.");
          beginAnswer();
        }
        return;
      }
      if (S.phase === "answering" && loud) { S.lastActivity = t; S.marks.speech_end = t; S.heardSomething = true; }
    }
    if (S.phase !== "answering" || S.mode === "type") return;
    const text = S.mode === "speech" ? heardText() : null;
    if (T.shouldEndTurn({ text, silentForMs: t - S.lastActivity, holding: S.holding, heardSomething: S.heardSomething })) {
      endTurn();
    }
  }

  function endTurn() {
    if (S.phase !== "answering") return;
    S.marks.turn_end = now();
    if (S.marks.speech_end === undefined) S.marks.speech_end = S.marks.turn_end;
    setAnswering(false);
    micState("Thinking...", false);
    if (S.mode === "speech") {
      const text = heardText();
      S.resultsBase = S.results.length;
      if (!text) { S.phase = "answering"; beginAnswer(); return; }
      S.marks.text_ready = now();
      submit(text);
    } else if (S.mode === "record") {
      S.phase = "sending";
      S.recorder.onstop = async () => {
        const blob = new Blob(S.chunks, { type: S.recorder.mimeType || "audio/webm" });
        const b64 = await toBase64(blob);
        liveLine("(transcribing...)");
        send({ type: "transcribe", audio: b64, mime: blob.type });
      };
      S.recorder.stop();
    }
  }

  function onWhisperText(text) {
    S.marks.text_ready = now();
    if (!text) { liveLine(""); notice("Whisper heard nothing. Try again."); beginAnswer(); return; }
    submit(text);
  }

  function submit(text) {
    S.phase = "waiting";
    S.pendingTurn = null;
    $("confirm").hidden = true;
    liveLine(text);
    send({ type: "answer", text });
  }

  function stopListening() {
    if (S.timer) { clearInterval(S.timer); S.timer = null; }
    if (S.rec && S.recOn) { try { S.rec.abort(); } catch (e) { /* ignore */ } }
    if (S.recorder && S.recorder.state === "recording") S.recorder.stop();
    micState("Mic off", false);
    setAnswering(false);
  }

  function switchMode(mode) {
    if (S.mode === mode) return;
    if (S.mode === "speech" && S.rec && S.recOn) { try { S.rec.abort(); } catch (e) { /* ignore */ } }
    S.mode = mode;
    $("type-mode").checked = mode === "type";
    $("typing").hidden = mode !== "type";
    if (mode === "type") micState("Typing", false);
  }

  // --- timing ----------------------------------------------------------------------------

  function maybeSendTiming() {
    const g = T.gaps(S.marks);
    if (g.reply === undefined || S.marks.sent_timing) return;
    if ($("voice-on").checked && S.mode !== "type" && S.marks.first_audio === undefined) return;
    S.marks.sent_timing = true;
    send({ type: "timing", ...g, server: S.serverMs, turn_id: S.lastTurnId, mode: S.mode });
  }

  function toBase64(blob) {
    return new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(String(r.result).split(",")[1] || "");
      r.onerror = reject;
      r.readAsDataURL(blob);
    });
  }

  // --- the controls ----------------------------------------------------------------------

  const REMEMBER = ["name", "company", "role", "seniority", "round", "minutes"];
  const form = $("setup-form");
  for (const k of REMEMBER) {
    const v = localStorage.getItem("mi_" + k);
    if (v) form.elements[k].value = v;
  }

  function goLive() {
    $("setup").hidden = true;
    $("live").hidden = false;
    notice("");
    if (!SR) switchMode(window.MediaRecorder && navigator.mediaDevices ? "record" : "type");
    if (!SR) notice(S.mode === "record" ? "This browser has no speech recognition, so answers are recorded and sent to Whisper."
                                        : "This browser cannot use the mic here, so this session uses typing.");
    // Speaking needs a click first in Chrome; this is that click.
    if ("speechSynthesis" in window) speechSynthesis.getVoices();
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    $("start").disabled = true;
    const fd = new FormData(form);
    for (const k of REMEMBER) localStorage.setItem("mi_" + k, fd.get(k) || "");
    const data = {};
    for (const k of REMEMBER) data[k] = fd.get(k);
    data.practice_test = fd.get("practice_test") === "on";
    const file = form.elements.resume.files[0];
    if (file) data.resume = { name: file.name, data: await toBase64(file) };
    goLive();
    connect({ type: "start", form: data });
  });

  $("resume-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const id = new FormData(e.target).get("session_id").trim();
    if (!id) return;
    S.sessionId = id;
    goLive();
    connect({ type: "resume", session_id: id });
  });

  $("done").addEventListener("click", () => {
    S.marks.speech_end = S.marks.speech_end ?? now();
    endTurn();
  });

  const hold = $("hold");
  const holdOn = (e) => { e.preventDefault(); S.holding = true; hold.classList.add("held"); micState("Thinking (held)", true); };
  const holdOff = () => {
    if (!S.holding) return;
    S.holding = false;
    hold.classList.remove("held");
    S.lastActivity = now(); // the silence clock starts again when you let go
    if (S.phase === "answering") micState(S.mode === "speech" ? "Listening" : "Recording", true);
  };
  hold.addEventListener("pointerdown", holdOn);
  hold.addEventListener("pointerup", holdOff);
  hold.addEventListener("pointerleave", holdOff);
  hold.addEventListener("keydown", (e) => { if (e.key === " " || e.key === "Enter") holdOn(e); });
  hold.addEventListener("keyup", holdOff);

  $("type-mode").addEventListener("change", (e) => {
    const typing = e.target.checked;
    switchMode(typing ? "type" : SR ? "speech" : "record");
    if (S.phase === "answering") beginAnswer();
  });

  function sendTyped() {
    const text = $("typed").value; // whole, never trimmed to a length
    if (!text.trim() || !S.pendingTurn) return;
    // Typed: no speech, so only the reply and the first sound are timed.
    S.marks = { text_ready: now() };
    S.firstAudioSeen = false;
    $("typed").value = "";
    setAnswering(false);
    submit(text);
  }
  $("send").addEventListener("click", sendTyped);
  $("typed").addEventListener("keydown", (e) => { if (e.key === "Enter" && e.ctrlKey) sendTyped(); });

  $("confirm").addEventListener("click", (e) => {
    const answer = e.target.dataset && e.target.dataset.answer;
    if (!answer || !S.pendingTurn) return;
    stopSpeaking();
    submit(answer);
  });

  $("stop").addEventListener("click", () => {
    stopSpeaking();
    stopListening();
    send({ type: "stop" });
  });

  $("voice-on").addEventListener("change", (e) => { if (!e.target.checked) stopSpeaking(); });

  // For the page tests and for poking at it in the console.
  window.__mi = { S, endTurn, switchMode };
})();
