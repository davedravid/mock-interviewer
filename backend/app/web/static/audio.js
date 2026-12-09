// Audio maths for the voice page, kept apart so Node can test it (backend/tests/js/audio.test.js).
// No browser APIs in here: it works on plain arrays of samples (-1 to 1).
(function (root) {
  "use strict";

  const RATE = 16000;            // what goes to Whisper: 16 kHz mono, all Whisper needs
  const FRAME_MS = 20;
  const MIN_LEVEL = 0.006;       // quietest level that can count as sound
  const NOISE_FACTOR = 2.5;      // sound means this many times louder than the room
  const KEEP_PAUSE_MS = 300;     // a long silence inside an answer shrinks to this
  const LONG_PAUSE_MS = 700;     // silences longer than this get shrunk
  const EDGE_MS = 200;           // quiet kept before the first and after the last sound

  // Mix down and resample to 16 kHz (simple averaging, enough for speech).
  function downsample(samples, fromRate, toRate = RATE) {
    if (fromRate === toRate) return Float32Array.from(samples);
    const ratio = fromRate / toRate;
    const out = new Float32Array(Math.floor(samples.length / ratio));
    for (let i = 0; i < out.length; i++) {
      const start = Math.floor(i * ratio);
      const end = Math.min(samples.length, Math.floor((i + 1) * ratio));
      let sum = 0;
      for (let j = start; j < end; j++) sum += samples[j];
      out[i] = end > start ? sum / (end - start) : 0;
    }
    return out;
  }

  function rms(samples, start, end) {
    let sum = 0;
    for (let i = start; i < end; i++) sum += samples[i] * samples[i];
    return end > start ? Math.sqrt(sum / (end - start)) : 0;
  }

  // Loudness of each 20 ms frame.
  function frameLevels(samples, rate = RATE) {
    const n = Math.round((rate * FRAME_MS) / 1000);
    const levels = [];
    for (let i = 0; i < samples.length; i += n) levels.push(rms(samples, i, Math.min(samples.length, i + n)));
    return levels;
  }

  // The room's noise: a low percentile of the frame levels.
  function noiseFloor(levels) {
    if (!levels.length) return 0;
    const sorted = [...levels].sort((a, b) => a - b);
    return sorted[Math.floor(sorted.length * 0.1)];
  }

  function threshold(floor) {
    return Math.max(MIN_LEVEL, floor * NOISE_FACTOR);
  }

  // Which frames hold sound, with one-frame gaps filled so a word is not split.
  function voicedFrames(levels) {
    const t = threshold(noiseFloor(levels));
    const v = levels.map((l) => l > t);
    for (let i = 1; i < v.length - 1; i++) if (!v[i] && v[i - 1] && v[i + 1]) v[i] = true;
    return v;
  }

  function voicedMs(samples, rate = RATE) {
    return voicedFrames(frameLevels(samples, rate)).filter(Boolean).length * FRAME_MS;
  }

  // Drop the quiet: edges cut to EDGE_MS, silences over LONG_PAUSE_MS shrunk to KEEP_PAUSE_MS.
  function trimSilence(samples, rate = RATE) {
    const n = Math.round((rate * FRAME_MS) / 1000);
    const v = voicedFrames(frameLevels(samples, rate));
    const first = v.indexOf(true);
    if (first < 0) return new Float32Array(0);
    const last = v.lastIndexOf(true);
    const edge = Math.round(EDGE_MS / FRAME_MS);
    const keep = Math.round(KEEP_PAUSE_MS / FRAME_MS);
    const long = Math.round(LONG_PAUSE_MS / FRAME_MS);
    const frames = [];
    let i = Math.max(0, first - edge);
    const stop = Math.min(v.length - 1, last + edge);
    while (i <= stop) {
      if (!v[i] && i > first && i < last) {
        let j = i;
        while (j <= last && !v[j]) j++;
        const run = j - i;
        const take = run > long ? keep : run;
        for (let k = 0; k < take; k++) frames.push(i + k);
        i = j;
        continue;
      }
      frames.push(i);
      i++;
    }
    const out = new Float32Array(frames.length * n);
    let o = 0;
    for (const f of frames) {
      const s = f * n;
      const e = Math.min(samples.length, s + n);
      for (let k = s; k < e; k++) out[o++] = samples[k];
    }
    return out.subarray(0, o);
  }

  // 16-bit PCM WAV bytes.
  function encodeWav(samples, rate = RATE) {
    const buf = new ArrayBuffer(44 + samples.length * 2);
    const d = new DataView(buf);
    const str = (off, s) => { for (let i = 0; i < s.length; i++) d.setUint8(off + i, s.charCodeAt(i)); };
    str(0, "RIFF"); d.setUint32(4, 36 + samples.length * 2, true); str(8, "WAVE");
    str(12, "fmt "); d.setUint32(16, 16, true); d.setUint16(20, 1, true); d.setUint16(22, 1, true);
    d.setUint32(24, rate, true); d.setUint32(28, rate * 2, true); d.setUint16(32, 2, true); d.setUint16(34, 16, true);
    str(36, "data"); d.setUint32(40, samples.length * 2, true);
    for (let i = 0; i < samples.length; i++) {
      const s = Math.max(-1, Math.min(1, samples[i]));
      d.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    return new Uint8Array(buf);
  }

  const api = { RATE, FRAME_MS, MIN_LEVEL, NOISE_FACTOR, downsample, frameLevels, noiseFloor, threshold,
    voicedFrames, voicedMs, trimSilence, encodeWav };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.AudioMath = api;
})(typeof window !== "undefined" ? window : globalThis);
