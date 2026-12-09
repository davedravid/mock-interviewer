// The interviewer personas (app/web/static/personas.js). Run by tests/test_web.py, or: node --test tests/js
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const P = require(path.join(__dirname, "..", "..", "app", "web", "static", "personas.js"));

const v = (name, lang) => ({ name, lang });
const EDGE = [v("Microsoft Aria Online (Natural) - English (United States)", "en-US"),
  v("Microsoft Neerja Online (Natural) - English (India)", "en-IN"),
  v("Microsoft Prabhat Online (Natural) - English (India)", "en-IN"),
  v("Microsoft Hemant - Hindi (India)", "hi-IN")];
const CHROME = [v("Microsoft David - English (United States)", "en-US"), v("Microsoft Zira - English (United States)", "en-US"),
  v("Google UK English Female", "en-GB"), v("Google UK English Male", "en-GB"), v("Google US English", "en-US")];

test("each persona has a name, a role and a portrait", () => {
  assert.ok(P.PERSONAS.length >= 3);
  for (const p of P.PERSONAS) assert.ok(p.id && p.name && p.title && p.portrait.includes("<svg"));
  assert.equal(new Set(P.PERSONAS.map((p) => p.id)).size, P.PERSONAS.length);
});

test("Edge gives the Indian English natural voices", () => {
  assert.match(P.voiceFor(P.byId("ananya"), EDGE).name, /Neerja/);
  assert.match(P.voiceFor(P.byId("arjun"), EDGE).name, /Prabhat/);
});

test("Chrome falls back to a voice of the right kind, never a non-English one", () => {
  assert.equal(P.voiceFor(P.byId("ananya"), CHROME).name, "Google UK English Female");
  assert.equal(P.voiceFor(P.byId("arjun"), CHROME).name, "Google UK English Male");
  assert.equal(P.voiceFor(P.byId("arjun"), [v("Microsoft Hemant - Hindi (India)", "hi-IN")]), null);
});

test("an unknown id gives the first persona, and initials come from your name", () => {
  assert.equal(P.byId("nobody").id, P.PERSONAS[0].id);
  assert.equal(P.initials("Priya Menon"), "PM");
  assert.equal(P.initials(""), "Y");
});
