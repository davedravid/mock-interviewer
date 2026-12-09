// The voice page's audio maths (app/web/static/audio.js). Run by tests/test_web.py, or: node --test tests/js
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const A = require(path.join(__dirname, "..", "..", "app", "web", "static", "audio.js"));

const R = A.RATE;
function tone(ms, amp = 0.2) {
  const n = Math.round((R * ms) / 1000);
  return Float32Array.from({ length: n }, (_, i) => amp * Math.sin((2 * Math.PI * 220 * i) / R));
}
function quiet(ms, amp = 0.001) {
  const n = Math.round((R * ms) / 1000);
  return Float32Array.from({ length: n }, (_, i) => amp * (i % 2 ? 1 : -1));
}
function join(...parts) {
  const out = new Float32Array(parts.reduce((a, p) => a + p.length, 0));
  let o = 0;
  for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
}

test("a silent recording has almost no voiced time", () => {
  assert.ok(A.voicedMs(quiet(3000)) < 100);
  assert.equal(A.trimSilence(quiet(3000)).length, 0);
});

test("voiced time counts the sound, not the pauses", () => {
  const ms = A.voicedMs(join(quiet(1000), tone(1000), quiet(2000), tone(500), quiet(1000)));
  assert.ok(ms >= 1400 && ms <= 1600, String(ms));
});

test("long silences shrink and the edges are cut, short pauses stay", () => {
  const audio = join(quiet(2000), tone(1000), quiet(3000), tone(1000), quiet(400), tone(500), quiet(2000));
  const out = A.trimSilence(audio);
  const outMs = (out.length / R) * 1000;
  // 2.5 s of sound + one 0.3 s kept pause + the 0.4 s short pause + two 0.2 s edges = 3.6 s
  assert.ok(outMs > 3400 && outMs < 3800, String(outMs));
});

test("a noisy room raises the bar for what counts as sound", () => {
  const noisy = join(quiet(2000, 0.01), tone(1000, 0.2), quiet(2000, 0.01));
  const ms = A.voicedMs(noisy);
  assert.ok(ms >= 900 && ms <= 1100, String(ms));
});

test("downsampling 48 kHz to 16 kHz keeps the length in time", () => {
  const out = A.downsample(new Float32Array(48000), 48000);
  assert.equal(out.length, 16000);
});

test("the WAV has a proper header and 2 bytes per sample", () => {
  const wav = A.encodeWav(tone(100));
  const head = String.fromCharCode(...wav.slice(0, 4)) + String.fromCharCode(...wav.slice(8, 12));
  assert.equal(head, "RIFFWAVE");
  assert.equal(wav.length, 44 + tone(100).length * 2);
});
