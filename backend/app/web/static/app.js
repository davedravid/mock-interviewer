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
    view: "v-setup", held: [], joined: false, planReady: false, lobbyReady: false, lobbyLoop: null, length: null,
  };

  // --- pages ---------------------------------------------------------------------------------

  const VIEWS = ["v-setup", "v-lobby", "v-call", "v-saved", "v-wrap", "v-results"];
  function show(view) {
    for (const v of VIEWS) $(v).hidden = v !== view;
    S.view = view;
    window.scrollTo(0, 0);
  }

  // --- small page helpers ----------------------------------------------------------------

  function firstName(name) { return (name || "").trim().split(/\s+/)[0] || ""; }

  // Every server line goes to Details. The page itself only moves the plain steps along.
  const SETUP_STEPS = [
    [/resume|session|practice test|setting up/i, "resume"],
    [/research|brief|searches|company/i, "company"],
    [/memory|planning|skills/i, "plan"],
  ];
  const WRAP_STEPS = [[/grading|scor/i, "score"], [/debrief|stor|suggest|practise|weakest/i, "next"]];

  function step(listId, name) {
    const items = [...$(listId).children];
    const at = items.findIndex((li) => li.dataset.step === name);
    if (at < 0) return;
    items.forEach((li, i) => {
      if (i < at) { li.classList.add("done"); li.classList.remove("active"); }
      else if (i === at && !li.classList.contains("done")) li.classList.add("active");
    });
  }
  function allDone(listId) {
    for (const li of $(listId).children) { li.classList.add("done"); li.classList.remove("active"); }
  }

  function status(text) {
    $("log").textContent += (text || "") + "\n";
    const line = (text || "").trim();
    if (!line) return;
    const map = S.view === "v-wrap" ? WRAP_STEPS : S.view === "v-lobby" && !S.planReady ? SETUP_STEPS : [];
    for (const [re, name] of map) if (re.test(line)) step(S.view === "v-wrap" ? "wrap-steps" : "steps", name);
  }
  function notice(text) {
    const id = S.view === "v-lobby" ? "lobby-notice" : "notice";
    $(id).textContent = text;
    $(id).hidden = !text;
  }
  function micState(text, on) {
    $("mic-state").textContent = text;
    $("mic-state").classList.toggle("on", !!on);
    $("meter").classList.toggle("on", !!on);
  }
  // What the interviewer looks like it is doing: speaking, listening, thinking or idle.
  function ivState(state) {
    const name = firstName(S.persona.name);
    const labels = { speaking: "Speaking", listening: "Listening to you", thinking: name + " is thinking", idle: "In the call" };
    $("iv-ring").className = "ring huge " + state;
    $("iv-state").className = "state " + state;
    $("iv-state").textContent = labels[state] || state;
  }
  function addLine(speaker, text) {
    const make = () => {
      const div = document.createElement("div");
      div.className = "line " + speaker;
      const tag = document.createElement("span");
      tag.className = "who-tag";
      tag.textContent = speaker === "interviewer" ? firstName(S.persona.name) : "You";
      div.appendChild(tag);
      div.appendChild(document.createTextNode(text));
      return div;
    };
    $("transcript").appendChild(make());
    $("end-transcript").appendChild(make());
    $("transcript").scrollTop = $("transcript").scrollHeight;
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
    $("pause-text").textContent = holding ? "Holding, take your time" : "Sending when this fills";
  }
  // The level bars: scaled to the cutoff, so normal speech fills them and the room's noise barely shows.
  function meter(lv, cutoff) {
    const bars = $("meter").children;
    const scale = [0.6, 0.85, 1, 0.85, 0.6];
    const x = cutoff ? Math.min(1, Math.sqrt(lv / (cutoff * 4))) : 0;
    for (let i = 0; i < bars.length; i++) {
      const h = Math.max(4, Math.min(24, Math.round(4 + x * 20 * scale[i] / 0.8)));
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

  function sample(p) {
    if (!("speechSynthesis" in window)) return;
    speechSynthesis.cancel();
    const was = S.persona;
    S.persona = p;
    S.voice = null;
    const name = firstName(form.elements.name.value) || "there";
    speechSynthesis.speak(utter("Hi " + name + ", I am " + firstName(p.name) + ". I will be your interviewer today."));
    S.persona = was;
    S.voice = null;
  }

  function choosePersona(p) {
    S.persona = p;
    S.voice = null;
    localStorage.setItem("mi_persona", p.id);
    voiceHint();
    renderPersonas();
    $("personas").querySelector('[aria-checked="true"]').focus();
  }

  function renderPersonas() {
    const box = $("personas");
    box.innerHTML = "";
    for (const p of P.PERSONAS) {
      const card = document.createElement("div");
      const on = p.id === S.persona.id;
      card.className = "persona";
      card.setAttribute("role", "radio");
      card.setAttribute("aria-checked", String(on));
      card.tabIndex = on ? 0 : -1;
      card.innerHTML = '<div class="portrait">' + p.portrait + '</div><div><div class="p-name"></div><div class="p-title"></div>' +
        '<div class="p-blurb"></div></div><button type="button" class="p-hear">Play voice</button>';
      card.querySelector(".p-name").textContent = p.name;
      card.querySelector(".p-title").textContent = p.title;
      card.querySelector(".p-blurb").textContent = p.blurb;
      card.querySelector(".p-hear").addEventListener("click", (e) => { e.stopPropagation(); sample(p); });
      card.addEventListener("click", () => choosePersona(p));
      card.addEventListener("keydown", (e) => {
        const i = P.PERSONAS.indexOf(p);
        if (e.key === "ArrowDown" || e.key === "ArrowRight") { e.preventDefault(); choosePersona(P.PERSONAS[(i + 1) % P.PERSONAS.length]); }
        if (e.key === "ArrowUp" || e.key === "ArrowLeft") { e.preventDefault(); choosePersona(P.PERSONAS[(i + P.PERSONAS.length - 1) % P.PERSONAS.length]); }
        if (e.key === " " || e.key === "Enter") { e.preventDefault(); choosePersona(p); }
      });
      box.appendChild(card);
    }
  }

  function showPersona() {
    for (const id of ["iv-portrait", "lobby-portrait", "wrap-portrait", "saved-portrait", "end-portrait"]) {
      $(id).innerHTML = S.persona.portrait;
    }
    $("iv-name").textContent = S.persona.name;
    $("you-avatar").textContent = P.initials(S.you || "You");
    $("you-name").textContent = firstName(S.you) || "You";
  }

  // --- the connection --------------------------------------------------------------------

  function connect(first) {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    S.ws = new WebSocket(proto + "://" + location.host + "/ws");
    S.ws.onopen = () => send(first);
    S.ws.onmessage = (e) => onMessage(JSON.parse(e.data));
    S.ws.onclose = () => {
      if (!["finished", "stopped", "ending"].includes(S.phase)) {
        notice("The connection dropped. Your answers so far are saved" +
          (S.sessionId ? ". Continue later with the code " + S.sessionId : "") + ".");
        stopListening();
        stopClock();
      }
    };
  }

  const ROUND_NAMES = { behavioural: "Behavioural", product_sense: "Product sense", metrics_analytics: "Metrics",
    strategy: "Strategy", execution: "Execution", experience: "Your experience", screening: "Screening" };

  function onMessage(m) {
    // Before you join, the interviewer's first lines wait in the lobby.
    if (!S.joined && (m.type === "turn" || (m.type === "your_turn" && m.kind !== "confirm_company"))) {
      S.held.push(m);
      if (m.type === "your_turn") lobbyReady();
      return;
    }
    switch (m.type) {
      case "status": status(m.text); break;
      case "error":
        if (!S.sessionId) {
          stopLobby();
          show("v-setup");
          $("setup-error").textContent = m.text;
          $("setup-error").hidden = false;
          $("start").disabled = false;
        } else {
          notice(m.text);
          if (S.phase === "sending" || S.phase === "waiting") beginAnswer();
        }
        break;
      case "plan": onPlan(m); break;
      case "turn": onTurn(m); break;
      case "your_turn": onYourTurn(m); break;
      case "transcript": onWhisperText(m); break;
      case "transcribe_failed":
        sttNote("error", m.reason);
        if (S.mode === "record") {
          notice("That answer did not come through. Please type this one.");
          switchMode("type");
        } else {
          notice("That answer did not come through. Please say it again.");
        }
        beginAnswer();
        break;
      case "finished":
        S.phase = "finished";
        setAnswering(false);
        stopClock();
        afterSpeech(() => { stopListening(); toWrap(); });
        break;
      case "debrief": onDebrief(m); break;
      case "timing_summary": onTiming(m); break;
      case "stopped": onStopped(m); break;
    }
  }

  function onPlan(m) {
    S.sessionId = m.session_id;
    S.planReady = true;
    localStorage.setItem("mi_persona_" + m.session_id, S.persona.id);
    $("plan-text").textContent = m.text;
    S.length = m.length_minutes;
    allDone("steps");
    step("steps", "join");
    $("lobby-title").textContent = firstName(S.persona.name) + " is joining";
    if (m.company) {
      $("call-title").textContent = [m.company, m.role, ROUND_NAMES[m.round_type] || m.round_type].filter(Boolean).join(", ");
      $("results-sub").textContent = $("call-title").textContent;
    }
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
    $("caption").textContent = m.text;
    addLine("interviewer", m.text);
    speak(m.text);
  }

  function onYourTurn(m) {
    S.pendingTurn = m;
    if (m.server_ms !== undefined) S.serverMs = m.server_ms;
    if (m.of) {
      $("progress").hidden = false;
      $("progress").textContent = m.kind === "closing" ? "Wrapping up" : "Question " + m.question + " of " + m.of;
    }
    if (m.kind === "confirm_company") {
      $("lobby-confirm-prompt").textContent = m.prompt;
      $("lobby-confirm").hidden = false;
      return;
    }
    // Barge-in is possible from here: listening starts now, answering when the voice ends or you talk over it.
    // Typing: the box opens at once, the voice can keep talking (sending stops it).
    S.phase = S.mode !== "type" && (S.queue.length || speechSynthesis.speaking) ? "speaking" : "answering";
    if (S.phase === "answering") beginAnswer();
    else listen();
    if (!S.voiceOn || S.mode === "type") maybeSendTiming();
  }

  // --- the lobby ---------------------------------------------------------------------------

  function lobbyReady() {
    if (S.lobbyReady) return;
    S.lobbyReady = true;
    allDone("steps");
    $("lobby-title").textContent = firstName(S.persona.name) + " is ready for you";
    $("join").disabled = false;
    $("join").textContent = "Join the interview";
    $("join").focus();
  }

  // The mic check: a level bar and a word that says we can hear you.
  async function lobbyMic() {
    if (S.mode === "type") { $("mic-help").textContent = "You are typing your answers, so no mic is needed."; return; }
    $("mic-help").textContent = "Stay quiet for a second while we measure the room.";
    if (!(await openMic())) {
      $("mic-help").textContent = "Your mic is blocked. Allow it in the address bar, or type your answers.";
      $("lobby-type").checked = true;
      return;
    }
    $("mic-help").textContent = "Now say something, like your name.";
    let heardMs = 0;
    let last = now();
    const loop = () => {
      if (S.view !== "v-lobby") return;
      const t = now();
      const lv = level();
      const cut = soundLevel();
      $("lobby-level").style.width = Math.round(Math.min(1, Math.sqrt(lv / (cut * 4))) * 100) + "%";
      if (lv > cut) heardMs += t - last;
      last = t;
      if (heardMs > 400) $("mic-heard").textContent = "Sounds good. We can hear you.";
      S.lobbyLoop = requestAnimationFrame(loop);
    };
    loop();
  }
  function stopLobby() {
    if (S.lobbyLoop) cancelAnimationFrame(S.lobbyLoop);
  }

  function join() {
    if (S.joined) return;
    S.joined = true;
    stopLobby();
    S.voiceOn = $("lobby-voice").checked;
    const vt = $("voice-toggle");
    vt.setAttribute("aria-pressed", String(S.voiceOn));
    vt.querySelector("span").textContent = S.voiceOn ? "Voice on" : "Voice off";
    if ($("lobby-type").checked && S.mode !== "type") switchMode("type");
    show("v-call");
    setAnswering(false);
    ivState("idle");
    liveText("");
    startClock(S.length);
    // Speaking needs a click first in Chrome; this is that click.
    if ("speechSynthesis" in window) speechSynthesis.getVoices();
    const held = S.held;
    S.held = [];
    for (const m of held) onMessage(m);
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
      notice("Your mic is blocked or missing, so this interview uses typing. Allow the mic in the address bar to talk.");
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
      notice("Your mic is blocked, so this interview uses typing. Allow the mic in the address bar to talk.");
      switchMode("type");
    } else {
      notice("Live captions stopped working, so your words show after each answer.");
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
    el.textContent = "Backup transcript used: " + (reason || FALLBACK_TEXT[fallback] || fallback);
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
    $("lobby-confirm").hidden = true;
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
    $("v-call").classList.toggle("typing-mode", typing);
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

  // --- the ending ----------------------------------------------------------------------------

  function toWrap() {
    show("v-wrap");
    $("wrap-title").textContent = firstName(S.persona.name) + " is writing your feedback";
    step("wrap-steps", "review");
  }

  function onStopped(m) {
    S.phase = "stopped";
    stopListening();
    stopClock();
    show("v-saved");
    $("saved-code").textContent = m.session_id;
    $("saved-where").textContent = m.synced ? "Saved to your account and on this computer."
                                            : "Saved on this computer. It reaches your account the next time it syncs.";
    $("saved-continue").onclick = () => { location.hash = "continue=" + m.session_id; location.reload(); };
  }

  const SHORT = { structure: "Structure", depth: "Depth", impact: "Impact", ownership: "Ownership", communication: "Communication" };

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  function level3(v) { return v < 2.5 ? "lv-low" : v < 3.5 ? "lv-mid" : "lv-high"; }

  function onDebrief(m) {
    allDone("wrap-steps");
    show("v-results");
    $("debrief").textContent = m.text;
    $("results-title").textContent = "Your feedback from " + firstName(S.persona.name);
    const r = m.report;
    if (!r) {
      $("end-summary").textContent = m.graded ? "Your answers are scored. The full write-up is under Details."
        : "Your answers are saved, but the feedback could not be written just now. Details says how to get it later.";
      return;
    }
    $("end-summary").textContent = r.summary || "";
    const dims = Object.keys(SHORT);
    const graded = (r.questions || []).filter((q) => q.graded && q.scores);

    if (graded.length) {
      const box = $("dim-bars");
      box.innerHTML = "";
      for (const d of dims) {
        const vals = graded.map((q) => q.scores[d]).filter((v) => typeof v === "number");
        if (!vals.length) continue;
        const avg = vals.reduce((a, b) => a + b, 0) / vals.length;
        const row = el("div", "dim");
        row.appendChild(el("div", "dim-name", SHORT[d]));
        const track = el("div", "dim-track");
        const fill = el("div", "dim-fill " + level3(avg));
        fill.style.width = (avg / 5) * 100 + "%";
        track.appendChild(fill);
        row.appendChild(track);
        row.appendChild(el("div", "dim-val", avg.toFixed(1)));
        box.appendChild(row);
      }
      $("dims").hidden = !box.children.length;
    }

    if (r.questions && r.questions.length) {
      const table = $("score-table");
      table.innerHTML = "";
      const head = el("div", "score-row head");
      head.setAttribute("role", "row");
      head.appendChild(el("div", "", "Question"));
      for (const d of dims) head.appendChild(el("div", "", SHORT[d]));
      table.appendChild(head);
      for (const q of r.questions) {
        const row = el("div", "score-row");
        row.setAttribute("role", "row");
        row.appendChild(el("div", "q", "Question " + q.position));
        for (const d of dims) {
          const v = q.scores ? q.scores[d] : undefined;
          row.appendChild(v === undefined || v === null ? el("div", "score none", q.graded ? "–" : "Not reached")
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
        li.appendChild(el("span", "tag", "Question " + i.position + ", " + String(i.dimension).toLowerCase() + ", " + i.score + " of 5"));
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
      body.appendChild(el("p", "", "Question " + w.position + (w.question ? ": " + w.question : "")));
      body.appendChild(el("p", "hint", "Averaged " + w.average + " out of 5."));
      if (w.story_title) {
        body.appendChild(el("p", "", "Try it with your story " + w.story_title + " (" + w.story_why + ")."));
        const ol = el("ol");
        for (const s of w.outline || []) ol.appendChild(el("li", "", s));
        body.appendChild(ol);
      } else if (w.story_why) {
        body.appendChild(el("p", "", "A stronger answer: " + w.story_why + "."));
      }
      $("weakest").hidden = false;
    }
  }

  function onTiming(m) {
    $("timing").textContent = (m.lines || []).join("\n");
  }

  // --- the controls ----------------------------------------------------------------------

  const REMEMBER = ["name", "company", "role", "seniority", "round", "minutes", "difficulty"];
  const form = $("setup-form");
  for (const k of REMEMBER) {
    const v = localStorage.getItem("mi_" + k);
    if (v && form.elements[k]) form.elements[k].value = v;
  }
  renderPersonas();
  voiceHint();

  form.elements.jd.addEventListener("change", () => {
    const f = form.elements.jd.files[0];
    $("jd-file-text").parentElement.classList.toggle("has-file", !!f);
    $("jd-file-text").textContent = f ? "Job post file: " + f.name : "Or add it as a PDF, TXT or MD file";
  });

  form.elements.resume.addEventListener("change", () => {
    const f = form.elements.resume.files[0];
    $("drop").classList.toggle("has-file", !!f);
    $("drop-text").textContent = f ? f.name : "Add a PDF, TXT or MD file so questions can use your experience";
  });

  function goLobby(resuming) {
    S.you = form.elements.name.value || S.you;
    S.held = [];
    S.joined = false;
    showPersona();
    show("v-lobby");
    notice("");
    $("join").disabled = true;
    $("join").textContent = "Preparing your questions";
    if (resuming) {
      $("lobby-title").textContent = "Picking up where you left off";
      allDone("steps");
      step("steps", "join");
      S.planReady = true;
    } else {
      $("lobby-title").textContent = "Getting your interview ready";
      step("steps", "resume");
    }
    if (!SR) switchMode(window.MediaRecorder && navigator.mediaDevices ? "record" : "type");
    if (S.mode === "type") $("lobby-type").checked = true;
    lobbyMic();
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const missing = [];
    for (const k of ["name", "company", "role", "seniority"]) {
      const input = form.elements[k];
      const empty = !input.value.trim();
      input.setAttribute("aria-invalid", String(empty));
      if (empty) missing.push(input.closest("label").firstChild.textContent.trim().toLowerCase());
    }
    if (missing.length) {
      $("setup-error").textContent = "Add your " + missing.join(", ").replace(/, ([^,]*)$/, " and $1") + " to start.";
      $("setup-error").hidden = false;
      return;
    }
    $("setup-error").hidden = true;
    $("start").disabled = true;
    const fd = new FormData(form);
    for (const k of REMEMBER) localStorage.setItem("mi_" + k, fd.get(k) || "");
    const data = {};
    for (const k of REMEMBER) data[k] = fd.get(k);
    data.practice_test = fd.get("practice_test") === "on";
    data.difficulty = fd.get("difficulty") === "tough" ? "tough" : "standard";
    data.jd_text = (fd.get("jd_text") || "").trim();
    const jdFile = form.elements.jd.files[0];
    if (jdFile) data.jd = { name: jdFile.name, data: await toBase64(jdFile) };
    data.interviewer = firstName(S.persona.name);
    const file = form.elements.resume.files[0];
    if (file) data.resume = { name: file.name, data: await toBase64(file) };
    goLobby(false);
    connect({ type: "start", form: data });
  });

  function resumeSession(id) {
    S.sessionId = id;
    S.resumed = true;
    S.persona = P.byId(localStorage.getItem("mi_persona_" + id) || S.persona.id);
    goLobby(true);
    connect({ type: "resume", session_id: id });
  }

  $("show-continue").addEventListener("click", () => $("continue-dialog").showModal());
  $("resume-form").addEventListener("submit", (e) => {
    const id = new FormData(e.target).get("session_id").trim();
    if (!id) { e.preventDefault(); return; }
    resumeSession(id);
  });
  for (const b of document.querySelectorAll("[data-close]")) b.addEventListener("click", () => b.closest("dialog").close());
  for (const b of document.querySelectorAll("[data-home]")) {
    b.addEventListener("click", () => { location.hash = ""; location.reload(); });
  }

  $("join").addEventListener("click", join);
  $("lobby-cancel").addEventListener("click", () => {
    if (S.sessionId) send({ type: "stop" });
    location.hash = "";
    location.reload();
  });
  $("lobby-type").addEventListener("change", (e) => {
    if (e.target.checked) $("mic-help").textContent = "You are typing your answers, so no mic is needed.";
  });
  $("lobby-confirm").addEventListener("click", (e) => {
    const answer = e.target.dataset && e.target.dataset.answer;
    if (!answer || !S.pendingTurn) return;
    $("lobby-confirm").hidden = true;
    submit(answer);
    S.phase = "idle";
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
    if (S.phase === "answering") micState("Listening", true);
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

  function drawer(open) {
    $("drawer").hidden = !open;
    $("transcript-toggle").setAttribute("aria-expanded", String(open));
    if (open) $("drawer-close").focus();
  }
  $("transcript-toggle").addEventListener("click", () => drawer($("drawer").hidden));
  $("drawer-close").addEventListener("click", () => { drawer(false); $("transcript-toggle").focus(); });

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

  // End call: a choice between feedback now and finishing later.
  $("stop").addEventListener("click", () => $("end-dialog").showModal());
  $("end-feedback").addEventListener("click", () => {
    $("end-dialog").close();
    S.phase = "ending";
    stopSpeaking();
    stopListening();
    stopClock();
    toWrap();
    send({ type: "end" });
  });
  $("end-save").addEventListener("click", () => {
    $("end-dialog").close();
    stopSpeaking();
    stopListening();
    send({ type: "stop" });
  });
  $("copy-code").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("saved-code").textContent);
      $("copy-code").textContent = "Copied";
    } catch (e) { /* the code is on screen to copy by hand */ }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("drawer").hidden) drawer(false);
  });

  const hashed = /continue=([\w-]+)/.exec(location.hash);
  if (hashed) resumeSession(hashed[1]);
  else show("v-setup");

  // For the page tests and for poking at it in the console.
  window.__mi = { S, endTurn, switchMode, onMessage, show, join };
})();
