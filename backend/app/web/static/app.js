// The voice page. One WebSocket to the server; the server runs the interview graph.
// Speech to text: every spoken answer is recorded and sent to Groq Whisper through the server.
// The browser's recognition (en-IN) shows your words live and is the fallback when Whisper is
// not used (limit, error, silence, invented text). If the mic itself fails, typing.
(function () {
  "use strict";
  const T = window.Turn;
  const A = window.AudioMath;
  const P = window.Personas;
  const $ = (id) => document.getElementById(id);
  const now = () => performance.now();
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const TICK_MS = 100;
  const CALIBRATE_MS = 700;     // the room's noise is measured for this long when the mic opens
  const VOICED_MS = 300;        // sound this long (in total) counts as having said something
  const PRE_ROLL_MS = 1500;     // audio kept from before a barge-in, so your first words reach Whisper
  const BARGE_LEVEL_MS = 400;   // sound this long while the interviewer talks counts as you (recording mode)

  const S = {
    ws: null,
    sessionId: null,
    persona: P.byId(localStorage.getItem("mi_persona")),
    you: localStorage.getItem("mi_name") || "",
    mode: "speech",        // "speech" (browser), "record" (Whisper) or "type"
    phase: "idle",         // idle | answering | sending | waiting | speaking | finished | stopped
    pendingTurn: null,     // the your_turn message we owe an answer to
    voiceOn: true,
    rec: null, recOn: false, resultsBase: 0, results: [],
    stream: null, analyser: null, levelBuf: null, loudSince: 0, floor: 0.004, loudMs: 0, lastTick: 0,
    ctx: null, pcm: [], pcmLen: 0, pcmOn: false, pcmOk: false,
    recorder: null, chunks: [],
    holding: false, lastActivity: 0, heardSomething: false,
    queue: [], speakingText: "", voice: null,
    marks: {}, lastTurnId: null, serverMs: undefined, firstAudioSeen: false, timer: null,
    clock: { endsAt: null, startedAt: null, handle: null },
  };

  // --- small page helpers ----------------------------------------------------------------

  function firstName(name) { return (name || "").trim().split(/\s+/)[0] || ""; }

  function status(text) {
    $("log").textContent += (text || "") + "\n";
    const line = (text || "").trim();
    if (!line) return;
    const li = document.createElement("li");
    li.textContent = line.length > 110 ? line.slice(0, 107) + "..." : line;
    const ol = $("status");
    ol.appendChild(li);
    while (ol.children.length > 5) ol.firstChild.remove();
  }
  function notice(text) {
    $("notice").textContent = text;
    $("notice").hidden = !text;
  }
  function micState(text, on) {
    $("mic-state").textContent = text;
    $("mic-state").classList.toggle("on", !!on);
    $("meter").classList.toggle("on", !!on);
  }
  // What the interviewer looks like it is doing: speaking, listening, thinking or idle.
  function ivState(state) {
    const labels = { speaking: "Speaking", listening: "Listening", thinking: "Thinking", idle: "In the call" };
    $("iv-ring").className = "ring " + state;
    $("iv-state").className = "state-pill " + state;
    $("iv-state").textContent = labels[state] || state;
  }
  function addLine(speaker, text) {
    const div = document.createElement("div");
    div.className = "line " + speaker;
    const tag = document.createElement("span");
    tag.className = "who-tag";
    tag.textContent = speaker === "interviewer" ? firstName(S.persona.name) : "You";
    div.appendChild(tag);
    div.appendChild(document.createTextNode(text));
    $("transcript").appendChild(div);
    $("transcript").scrollTop = $("transcript").scrollHeight;
    return div;
  }
  function liveText(text) {
    const el = $("live-text");
    el.classList.toggle("empty", !text);
    el.textContent = text || (S.mode === "type" ? "Type your answer below." : "Your words show here as you speak.");
    el.scrollTop = el.scrollHeight;
  }
  function pauseMeter(fraction, holding) {
    const show = S.phase === "answering" && S.mode !== "type" && (fraction > 0.04 || holding);
    $("pause").hidden = !show;
    $("pause").classList.toggle("held", !!holding);
    $("pause-fill").style.width = Math.round((holding ? 0 : fraction) * 100) + "%";
    $("pause-text").textContent = holding ? "Holding, take your time" : "Pausing, sends when this fills";
  }
  // The level bars: scaled to the cutoff, so normal speech fills them and the room's noise barely shows.
  function meter(lv, cutoff) {
    const bars = $("meter").children;
    const scale = [0.6, 0.85, 1, 0.85, 0.6];
    const x = cutoff ? Math.min(1, Math.sqrt(lv / (cutoff * 4))) : 0;
    for (let i = 0; i < bars.length; i++) {
      const h = Math.max(4, Math.min(22, Math.round(4 + x * 18 * scale[i] / 0.8)));
      bars[i].style.height = h + "px";
    }
    $("meter").classList.toggle("loud", !!cutoff && lv > cutoff);
  }
  function send(msg) {
    if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send(JSON.stringify(msg));
  }
  function setAnswering(on) {
    $("done").disabled = !on || S.mode === "type";
    $("hold").disabled = !on || S.mode === "type";
    $("send").disabled = !on;
  }

  // --- the persona -----------------------------------------------------------------------

  function renderPersonas() {
    const box = $("personas");
    box.innerHTML = "";
    for (const p of P.PERSONAS) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "persona";
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(p.id === S.persona.id));
      b.innerHTML = '<div class="portrait">' + p.portrait + "</div><div><div class='p-name'></div><div class='p-title'></div><div class='p-blurb'></div></div>";
      b.querySelector(".p-name").textContent = p.name;
      b.querySelector(".p-title").textContent = p.title;
      b.querySelector(".p-blurb").textContent = p.blurb;
      b.addEventListener("click", () => {
        S.persona = p;
        S.voice = null;
        localStorage.setItem("mi_persona", p.id);
        voiceHint();
        renderPersonas();
      });
      box.appendChild(b);
    }
  }

  function showPersona() {
    $("iv-portrait").innerHTML = S.persona.portrait;
    $("end-portrait").innerHTML = S.persona.portrait;
    $("iv-name").textContent = S.persona.name;
    $("iv-title").textContent = S.persona.title + " · your interviewer";
    $("you-avatar").textContent = P.initials(S.you || "You");
  }

  // --- the connection --------------------------------------------------------------------

  function connect(first) {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    S.ws = new WebSocket(proto + "://" + location.host + "/ws");
    S.ws.onopen = () => send(first);
    S.ws.onmessage = (e) => onMessage(JSON.parse(e.data));
    S.ws.onclose = () => {
      if (S.phase !== "finished" && S.phase !== "stopped") {
        notice("The connection closed. Your answers are saved" + (S.sessionId ? ". Continue with session id " + S.sessionId : "") + ".");
        stopListening();
        stopClock();
      }
    };
  }

  const ROUND_NAMES = { behavioural: "Behavioural", product_sense: "Product sense", metrics_analytics: "Metrics",
    strategy: "Strategy", execution: "Execution", experience: "Experience", screening: "Screening" };

  function onMessage(m) {
    switch (m.type) {
      case "status": status(m.text); break;
      case "error":
        notice(m.text);
        if (!S.sessionId) { $("setup").hidden = false; $("live").hidden = true; $("start").disabled = false; }
        else if (S.phase === "sending" || S.phase === "waiting") beginAnswer();
        break;
      case "plan": onPlan(m); break;
      case "turn": onTurn(m); break;
      case "your_turn": onYourTurn(m); break;
      case "transcript": onWhisperText(m); break;
      case "transcribe_failed":
        sttNote("error", m.reason);
        if (S.mode === "record") {
          notice("Whisper could not transcribe that (" + m.reason + "). Type this answer instead.");
          switchMode("type");
        } else {
          notice("That answer could not be turned into text (" + m.reason + "). Please say it again.");
        }
        beginAnswer();
        break;
      case "finished":
        S.phase = "finished";
        setAnswering(false);
        stopClock();
        afterSpeech(() => { stopListening(); ivState("thinking"); $("iv-state").textContent = "Writing your debrief"; });
        break;
      case "debrief": onDebrief(m); break;
      case "timing_summary": onTiming(m); break;
      case "stopped":
        S.phase = "stopped";
        stopListening();
        stopClock();
        ivState("idle");
        notice("Saved" + (m.synced ? " to Supabase and on this computer" : " on this computer (run sync later)") +
          ". Continue later with session id " + m.session_id + ".");
        break;
    }
  }

  function onPlan(m) {
    S.sessionId = m.session_id;
    localStorage.setItem("mi_persona_" + m.session_id, S.persona.id);
    $("plan-text").textContent = m.text;
    $("session-chip").textContent = "Session " + m.session_id.slice(0, 8);
    $("session-chip").title = m.session_id;
    $("session-chip").hidden = false;
    status("Round ready.");
    if (m.company) {
      $("call-title").textContent = [m.company, m.role, ROUND_NAMES[m.round_type] || m.round_type].filter(Boolean).join(" · ");
    }
    startClock(m.length_minutes);
  }

  function onTurn(m) {
    if (m.speaker === "candidate") {
      liveText("");
      addLine("candidate", m.text);
      return;
    }
    if (S.marks.text_ready !== undefined && S.marks.reply_ready === undefined) S.marks.reply_ready = now();
    if (m.server_ms !== undefined) S.serverMs = m.server_ms;
    S.lastTurnId = m.turn_id;
    $("prep").hidden = true;
    $("caption").hidden = false;
    $("caption").textContent = m.text;
    addLine("interviewer", m.text);
    speak(m.text);
  }

  function onYourTurn(m) {
    S.pendingTurn = m;
    if (m.server_ms !== undefined) S.serverMs = m.server_ms;
    if (m.of) {
      $("progress").hidden = false;
      $("progress").textContent = m.kind === "closing" ? "Wrap-up" : "Question " + m.question + " of " + m.of;
    }
    if (m.kind === "confirm_company") {
      $("prep").hidden = true;
      $("confirm-prompt").textContent = m.prompt;
      $("confirm").hidden = false;
      speak(m.prompt);
      return;
    }
    // Barge-in is possible from here: listening starts now, answering when the voice ends or you talk over it.
    // Typing: the box opens at once, the voice can keep talking (sending stops it).
    S.phase = S.mode !== "type" && (S.queue.length || speechSynthesis.speaking) ? "speaking" : "answering";
    if (S.phase === "answering") beginAnswer();
    else listen();
    if (!S.voiceOn || S.mode === "type") maybeSendTiming();
  }

  // --- the clock -------------------------------------------------------------------------

  function fmt(ms) {
    const s = Math.max(0, Math.round(ms / 1000));
    return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  }
  function startClock(minutes) {
    if (S.clock.handle) return;
    if (minutes && !S.resumed) S.clock.endsAt = Date.now() + minutes * 60000;
    else S.clock.startedAt = Date.now();
    $("clock").hidden = false;
    const draw = () => {
      $("clock").textContent = S.clock.endsAt
        ? (S.clock.endsAt > Date.now() ? fmt(S.clock.endsAt - Date.now()) + " left" : "Over time")
        : fmt(Date.now() - S.clock.startedAt) + " since you rejoined";
    };
    draw();
    S.clock.handle = setInterval(draw, 1000);
  }
  function stopClock() {
    if (S.clock.handle) clearInterval(S.clock.handle);
    S.clock.handle = null;
    $("clock").hidden = true;
  }

  // --- text to speech --------------------------------------------------------------------

  function pickVoice() {
    return P.voiceFor(S.persona, speechSynthesis.getVoices());
  }
  function voiceHint() {
    const voices = "speechSynthesis" in window ? speechSynthesis.getVoices() : [];
    $("voice-hint").hidden = !voices.length || P.isNatural(pickVoice());
  }
  if ("speechSynthesis" in window) speechSynthesis.onvoiceschanged = () => { S.voice = null; voiceHint(); };

  function utter(text) {
    const u = new SpeechSynthesisUtterance(text);
    S.voice = S.voice || pickVoice();
    if (S.voice) { u.voice = S.voice; u.lang = S.voice.lang; } else u.lang = "en-IN";
    u.rate = S.persona.voice.rate;
    u.pitch = S.persona.voice.pitch;
    return u;
  }

  function speak(text) {
    if (!S.voiceOn || !("speechSynthesis" in window)) { ivState(S.phase === "answering" ? "listening" : "idle"); return; }
    S.speakingText = text;
    ivState("speaking");
    for (const sentence of T.splitSentences(text)) {
      const u = utter(sentence);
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
    if (S.phase !== "finished") ivState(S.phase === "answering" ? "listening" : "idle");
    while (afterSpeechCallbacks.length) afterSpeechCallbacks.shift()();
    if (S.phase === "speaking" && S.pendingTurn && S.pendingTurn.kind !== "confirm_company") beginAnswer();
  }

  // --- listening -------------------------------------------------------------------------

  async function openMic() {
    if (S.stream) return true;
    try {
      S.stream = await navigator.mediaDevices.getUserMedia(
        { audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    } catch (e) {
      notice("The microphone is blocked or missing (" + e.name + "), so this session uses typing.");
      switchMode("type");
      return false;
    }
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    S.ctx = ctx;
    try { await ctx.resume(); } catch (e) { /* ignore */ }
    const src = ctx.createMediaStreamSource(S.stream);
    S.analyser = ctx.createAnalyser();
    S.analyser.fftSize = 1024;
    S.levelBuf = new Float32Array(S.analyser.fftSize);
    src.connect(S.analyser);
    // The recorder for Whisper: raw samples, so silences can be measured and trimmed here.
    try {
      await ctx.audioWorklet.addModule("/static/recorder-worklet.js");
      const node = new AudioWorkletNode(ctx, "answer-recorder");
      node.port.onmessage = (ev) => keepSamples(ev.data);
      const mute = ctx.createGain();
      mute.gain.value = 0;
      src.connect(node);
      node.connect(mute);
      mute.connect(ctx.destination);
      S.pcmOk = !!A;
    } catch (e) {
      S.pcmOk = false;
      status("Recording for Whisper is not available here, so the browser's text is used.");
    }
    await calibrate();
    return true;
  }

  // Measure the room's own noise, so quiet speech still counts as sound.
  function calibrate() {
    return new Promise((resolve) => {
      const levels = [];
      const h = setInterval(() => levels.push(level()), 50);
      setTimeout(() => {
        clearInterval(h);
        if (levels.length) S.floor = A ? A.noiseFloor(levels) : Math.min(...levels);
        status("Mic ready. Room noise " + S.floor.toFixed(4) + ", sound above " + soundLevel().toFixed(4) + ".");
        resolve();
      }, CALIBRATE_MS);
    });
  }

  function soundLevel() {
    return A ? A.threshold(S.floor) : Math.max(0.006, S.floor * 2.5);
  }

  // Samples from the worklet. While you answer, all of them are kept; otherwise only the last
  // PRE_ROLL_MS, so a barge-in keeps its first words.
  function keepSamples(chunk) {
    S.pcm.push(chunk);
    S.pcmLen += chunk.length;
    if (!S.pcmOn) {
      const keep = (S.ctx.sampleRate * PRE_ROLL_MS) / 1000;
      while (S.pcm.length > 1 && S.pcmLen - S.pcm[0].length > keep) S.pcmLen -= S.pcm.shift().length;
    }
  }

  function startPcm(keepPreRoll) {
    if (!keepPreRoll) { S.pcm = []; S.pcmLen = 0; }
    S.pcmOn = S.pcmOk;
  }

  // The answer as 16 kHz WAV with long silences cut, plus how much of it was sound.
  function takeAnswerAudio() {
    S.pcmOn = false;
    const all = new Float32Array(S.pcmLen);
    let o = 0;
    for (const c of S.pcm) { all.set(c, o); o += c.length; }
    S.pcm = []; S.pcmLen = 0;
    const mono = A.downsample(all, S.ctx.sampleRate);
    const voicedMs = A.voicedMs(mono);
    return { wav: A.encodeWav(A.trimSilence(mono)), voicedMs };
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
        // What was heard so far in this answer stays; the new session's results start after it.
        S.carried = heardText();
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
    let text = S.carried || "";
    for (let i = S.resultsBase; i < S.results.length; i++) text += " " + S.results[i];
    return text.replace(/\s+/g, " ").trim();
  }

  function onResult(e) {
    for (let i = e.resultIndex; i < e.results.length; i++) S.results[i] = e.results[i][0].transcript;
    S.results.length = e.results.length;
    if (S.phase === "speaking") {
      S.carried = "";
      const heard = heardText();
      if (T.isBargeIn(heard, S.speakingText)) {
        stopSpeaking();
        status("You started talking, so the interviewer stopped.");
        S.resultsBase = Math.max(0, e.results.length - 1); // keep what you just said
        startAnswerClock();
        startPcm(true);
        S.phase = "answering";
        setAnswering(true);
        micState("Listening", true);
        ivState("listening");
      } else {
        S.resultsBase = S.results.length; // the interviewer's own voice: ignore it
      }
      return;
    }
    if (S.phase !== "answering") return;
    S.lastActivity = now();
    S.marks.speech_end = S.lastActivity;
    S.heardSomething = true;
    liveText(heardText());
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
    S.loudMs = 0;
  }

  async function beginAnswer(keepPreRoll) {
    if (!S.pendingTurn || S.phase === "finished" || S.phase === "stopped") return;
    S.phase = "answering";
    startAnswerClock();
    setAnswering(true);
    ivState("listening");
    if (S.mode === "type") {
      micState("Typing", false);
      liveText("");
      $("typed").focus();
      return;
    }
    if (!(await openMic())) { beginAnswer(); return; }
    if (S.mode === "speech") {
      S.carried = "";
      S.resultsBase = S.results.length;
      startRecognition();
      startPcm(false);
    } else if (S.pcmOk) {
      startPcm(!!keepPreRoll);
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
    const step = S.lastTick ? Math.min(500, t - S.lastTick) : TICK_MS;
    S.lastTick = t;
    const lv = level();
    // The room's own noise: follows quiet moments down at once and creeps up slowly.
    S.floor = Math.min(lv, S.floor + 0.00005);
    const loud = lv > soundLevel();
    meter(["answering", "speaking"].includes(S.phase) ? lv : 0, soundLevel());

    if (S.mode === "record" && S.phase === "speaking") {
      // You talking over the interviewer: sustained sound, not a blip.
      if (loud) { S.loudSince = S.loudSince || t; } else S.loudSince = 0;
      if (S.loudSince && t - S.loudSince > BARGE_LEVEL_MS) {
        S.loudSince = 0;
        stopSpeaking();
        status("You started talking, so the interviewer stopped.");
        beginAnswer(true);
      }
      return;
    }
    if (S.phase !== "answering" || S.mode === "type") { pauseMeter(0, false); return; }
    // Any sound counts as still talking: an "umm" or a breath keeps your turn open, even when
    // the browser's recognition has stalled.
    if (loud) {
      S.lastActivity = t;
      S.marks.speech_end = t;
      S.loudMs += step;
      if (S.loudMs >= VOICED_MS) S.heardSomething = true;
    }
    let text = S.mode === "speech" ? heardText() : null;
    // The browser heard nothing but the mic did: Whisper gets the recording, so end on sound alone.
    if (S.mode === "speech" && !text && S.pcmOk) text = null;
    const silentForMs = t - S.lastActivity;
    const heard = text ? true : S.heardSomething;
    pauseMeter(heard ? T.pauseProgress({ text, silentForMs, holding: S.holding }) : 0, S.holding && heard);
    if (T.shouldEndTurn({ text, silentForMs, holding: S.holding, heardSomething: S.heardSomething })) endTurn();
  }

  function endTurn() {
    if (S.phase !== "answering") return;
    S.marks.turn_end = now();
    if (S.marks.speech_end === undefined) S.marks.speech_end = S.marks.turn_end;
    setAnswering(false);
    pauseMeter(0, false);
    micState("Sent", false);
    const text = S.mode === "speech" ? heardText() : "";
    if (S.mode === "speech") { S.carried = ""; S.resultsBase = S.results.length; }
    if (S.mode !== "type" && S.pcmOk) {
      const { wav, voicedMs } = takeAnswerAudio();
      if (!text && voicedMs < 300) { S.phase = "answering"; beginAnswer(); return; }
      S.phase = "sending";
      ivState("thinking");
      liveText(text ? text + " ..." : "Turning your answer into text...");
      send({ type: "transcribe", audio: bytesToBase64(wav), mime: "audio/wav", browser_text: text,
             voiced_ms: Math.round(voicedMs) });
    } else if (S.mode === "speech") {
      if (!text) { S.phase = "answering"; beginAnswer(); return; }
      S.marks.text_ready = now();
      S.source = "browser";
      S.fallback = "error";
      sttNote("error");
      submit(text);
    } else if (S.mode === "record") {
      S.phase = "sending";
      ivState("thinking");
      S.recorder.onstop = async () => {
        const blob = new Blob(S.chunks, { type: S.recorder.mimeType || "audio/webm" });
        const b64 = await toBase64(blob);
        liveText("Turning your answer into text...");
        send({ type: "transcribe", audio: b64, mime: blob.type });
      };
      S.recorder.stop();
    }
  }

  function bytesToBase64(bytes) {
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    return btoa(bin);
  }

  const FALLBACK_TEXT = {
    silence: "almost no sound was recorded",
    limit: "the Whisper limit was reached",
    error: "Whisper was not available",
    invented: "Whisper's text looked invented",
    mismatch: "Whisper's text did not match what you said",
  };

  // The small note under your words when an answer used the browser's text instead of Whisper's.
  function sttNote(fallback, reason) {
    const el = $("stt-note");
    if (!fallback) { el.hidden = true; return; }
    el.textContent = "Browser text used: " + (reason || FALLBACK_TEXT[fallback] || fallback);
    el.hidden = false;
    status("Answer used the browser's text (" + fallback + ").");
  }

  function onWhisperText(m) {
    S.marks.text_ready = now();
    S.source = m.source || "whisper";
    S.fallback = m.fallback || null;
    sttNote(m.fallback, m.reason);
    if (!m.text) {
      liveText("");
      notice(m.fallback === "silence" ? "I did not catch any sound. Try again, a little closer to the mic."
                                      : "Nothing was heard. Try again.");
      beginAnswer();
      return;
    }
    notice("");
    submit(m.text);
  }

  function submit(text) {
    S.phase = "waiting";
    S.pendingTurn = null;
    $("confirm").hidden = true;
    liveText("");
    ivState("thinking");
    send({ type: "answer", text });
  }

  function stopListening() {
    if (S.timer) { clearInterval(S.timer); S.timer = null; }
    if (S.rec && S.recOn) { try { S.rec.abort(); } catch (e) { /* ignore */ } }
    if (S.recorder && S.recorder.state === "recording") S.recorder.stop();
    S.pcmOn = false;
    micState("Mic off", false);
    meter(0);
    pauseMeter(0, false);
    setAnswering(false);
  }

  function switchMode(mode) {
    if (S.mode === mode) return;
    if (S.mode === "speech" && S.rec && S.recOn) { try { S.rec.abort(); } catch (e) { /* ignore */ } }
    S.mode = mode;
    const typing = mode === "type";
    $("type-toggle").setAttribute("aria-pressed", String(typing));
    $("type-toggle").classList.toggle("toggle-on", typing);
    $("type-toggle").querySelector("span").textContent = typing ? "Speak" : "Type";
    $("typing").hidden = !typing;
    $("live").classList.toggle("typing-mode", typing);
    $("live-text").hidden = typing;
    if (typing) { micState("Typing", false); pauseMeter(0, false); }
    // Your turn already started while the voice talks: open the typing box now.
    if (typing && S.pendingTurn && S.phase === "speaking" && S.pendingTurn.kind !== "confirm_company") beginAnswer();
  }

  // --- timing ----------------------------------------------------------------------------

  function maybeSendTiming() {
    const g = T.gaps(S.marks);
    if (g.reply === undefined || S.marks.sent_timing) return;
    if (S.voiceOn && S.mode !== "type" && S.marks.first_audio === undefined) return;
    S.marks.sent_timing = true;
    send({ type: "timing", ...g, server: S.serverMs, turn_id: S.lastTurnId, mode: S.mode,
           source: S.mode === "type" ? "typed" : S.source, fallback: S.mode === "type" ? undefined : S.fallback || undefined });
  }

  function toBase64(blob) {
    return new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(String(r.result).split(",")[1] || "");
      r.onerror = reject;
      r.readAsDataURL(blob);
    });
  }

  // --- the debrief -----------------------------------------------------------------------

  const SHORT = { structure: "Structure", depth: "Depth", impact: "Impact", ownership: "Own role", communication: "Communication" };

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }

  function onDebrief(m) {
    $("live").hidden = true;
    $("end").hidden = false;
    $("debrief").textContent = m.text;
    window.scrollTo(0, 0);
    const r = m.report;
    if (!r) {
      $("end-summary").textContent = m.graded ? "Graded. The full text is below."
        : "Not graded yet. The full text below says why and how to grade it later.";
      return;
    }
    $("end-summary").textContent = r.summary || "";

    const dims = Object.keys(SHORT);
    if (r.questions && r.questions.length) {
      const table = $("score-table");
      table.innerHTML = "";
      const head = el("div", "score-row head");
      head.appendChild(el("div", "", "Question"));
      for (const d of dims) head.appendChild(el("div", "", SHORT[d]));
      table.appendChild(head);
      for (const q of r.questions) {
        const row = el("div", "score-row");
        const label = el("div", "q", "Q" + q.position);
        label.appendChild(el("small", "", q.question_id));
        row.appendChild(label);
        for (const d of dims) {
          const v = q.scores ? q.scores[d] : undefined;
          row.appendChild(v === undefined || v === null ? el("div", "score none", q.graded ? "-" : "Skipped")
                                                        : el("div", "score s" + v, String(v)));
        }
        table.appendChild(row);
      }
      $("scores").hidden = false;
    }

    const fill = (id, items) => {
      if (!items || !items.length) return;
      const ul = $(id).querySelector("ul");
      ul.innerHTML = "";
      for (const i of items) {
        const li = el("li");
        li.appendChild(el("span", "tag", "Q" + i.position + " · " + i.dimension + " · " + i.score + " of 5"));
        li.appendChild(el("div", "", i.reason));
        if (i.quote) li.appendChild(el("blockquote", "", "“" + i.quote + "”"));
        ul.appendChild(li);
      }
      $(id).hidden = false;
    };
    fill("strengths", r.strengths);
    fill("fixes", r.fixes);

    if (r.weakest) {
      const w = r.weakest;
      const body = $("weakest").querySelector(".body");
      body.innerHTML = "";
      body.appendChild(el("p", "", "Q" + w.position + ", " + w.average + " of 5 on average: " + (w.question || "")));
      if (w.story_title) {
        body.appendChild(el("p", "", "A stronger answer, from " + w.story_why + ": " + w.story_title));
        const ol = el("ol");
        for (const step of w.outline || []) ol.appendChild(el("li", "", step));
        body.appendChild(ol);
      } else if (w.story_why) {
        body.appendChild(el("p", "hint", "A stronger answer: " + w.story_why + "."));
      }
      $("weakest").hidden = false;
    }
  }

  const GAP_LABELS = { total: "You stop to first sound", reply: "Reply from the server", wait: "Pause before sending",
    to_text: "Speech to text", to_audio: "Reply to voice" };

  function onTiming(m) {
    $("timing").textContent = (m.lines || []).join("\n");
    const s = m.summary || {};
    const box = $("timing-stats");
    box.innerHTML = "";
    for (const k of Object.keys(GAP_LABELS)) {
      const g = s[k];
      if (!g || g.median === undefined || g.median === null) continue;
      const card = el("div", "stat");
      card.appendChild(el("div", "k", GAP_LABELS[k]));
      card.appendChild(el("div", "v", (g.median / 1000).toFixed(1) + " s"));
      card.appendChild(el("div", "s", "median over " + g.turns + " turns"));
      box.appendChild(card);
    }
    $("timing-card").hidden = !box.children.length;
  }

  // --- the controls ----------------------------------------------------------------------

  const REMEMBER = ["name", "company", "role", "seniority", "round", "minutes"];
  const form = $("setup-form");
  for (const k of REMEMBER) {
    const v = localStorage.getItem("mi_" + k);
    if (v) form.elements[k].value = v;
  }
  renderPersonas();

  $("preview-voice").addEventListener("click", () => {
    if (!("speechSynthesis" in window)) return;
    speechSynthesis.cancel();
    S.voice = null;
    const name = firstName(form.elements.name.value) || "there";
    speechSynthesis.speak(utter("Hi " + name + ", I am " + firstName(S.persona.name) + ". I will be your interviewer today."));
  });

  function goLive() {
    S.you = form.elements.name.value || S.you;
    showPersona();
    $("setup").hidden = true;
    $("live").hidden = false;
    notice("");
    setAnswering(false);
    ivState("thinking");
    $("iv-state").textContent = "Preparing your round";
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
    data.interviewer = firstName(S.persona.name);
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
    S.resumed = true;
    S.persona = P.byId(localStorage.getItem("mi_persona_" + id) || S.persona.id);
    goLive();
    connect({ type: "resume", session_id: id });
  });

  $("done").addEventListener("click", () => {
    S.marks.speech_end = S.marks.speech_end ?? now();
    endTurn();
  });

  const hold = $("hold");
  const holdOn = (e) => {
    e.preventDefault();
    S.holding = true;
    hold.classList.add("held");
    if (S.phase === "answering") micState("Holding, take your time", true);
  };
  const holdOff = () => {
    if (!S.holding) return;
    S.holding = false;
    hold.classList.remove("held");
    S.lastActivity = now(); // the pause clock starts again when you let go
    if (S.phase === "answering") micState(S.mode === "speech" ? "Listening" : "Recording", true);
  };
  hold.addEventListener("pointerdown", holdOn);
  hold.addEventListener("pointerup", holdOff);
  hold.addEventListener("pointerleave", holdOff);
  hold.addEventListener("keydown", (e) => { if (e.key === " " || e.key === "Enter") holdOn(e); });
  hold.addEventListener("keyup", holdOff);

  $("type-toggle").addEventListener("click", () => {
    switchMode(S.mode === "type" ? (SR ? "speech" : "record") : "type");
    if (S.phase === "answering") beginAnswer();
  });

  $("voice-toggle").addEventListener("click", (e) => {
    S.voiceOn = !S.voiceOn;
    const b = e.currentTarget;
    b.setAttribute("aria-pressed", String(S.voiceOn));
    b.querySelector("span").textContent = S.voiceOn ? "Voice on" : "Voice off";
    if (!S.voiceOn) stopSpeaking();
  });

  function sendTyped() {
    const text = $("typed").value; // whole, never trimmed to a length
    if (!text.trim() || !S.pendingTurn) return;
    // Typed: no speech, so only the reply and the first sound are timed.
    S.marks = { text_ready: now() };
    S.firstAudioSeen = false;
    $("typed").value = "";
    setAnswering(false);
    stopSpeaking();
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

  for (const tab of document.querySelectorAll(".tab")) {
    tab.addEventListener("click", () => {
      for (const t of document.querySelectorAll(".tab")) t.classList.toggle("active", t === tab);
      $("transcript").hidden = tab.dataset.tab !== "transcript";
      $("plan-text").hidden = tab.dataset.tab !== "plan";
      $("log").hidden = tab.dataset.tab !== "log";
    });
  }

  $("again").addEventListener("click", () => location.reload());

  // For the page tests and for poking at it in the console.
  window.__mi = { S, endTurn, switchMode, onMessage };
})();
