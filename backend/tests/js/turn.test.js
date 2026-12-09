// The voice page's turn rules (app/web/static/turn.js). Run by tests/test_web.py, or: node --test tests/js
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const T = require(path.join(__dirname, "..", "..", "app", "web", "static", "turn.js"));

const FINISHED = "I would start with the drivers because their churn is twice the riders churn.";

test("3 seconds of silence ends a finished-sounding answer, a 2 second pause does not", () => {
  assert.equal(T.shouldEndTurn({ text: FINISHED, silentForMs: 1000 }), false);
  assert.equal(T.shouldEndTurn({ text: FINISHED, silentForMs: 2900 }), false);
  assert.equal(T.shouldEndTurn({ text: FINISHED, silentForMs: 3000 }), true);
});

test("a pause after an unfinished word does not cut you off", () => {
  const midSentence = "I would start with the drivers because their churn is high and";
  assert.equal(T.silenceNeeded(midSentence), T.LONG_SILENCE_MS);
  assert.equal(T.shouldEndTurn({ text: midSentence, silentForMs: 4000 }), false);
  assert.equal(T.shouldEndTurn({ text: midSentence, silentForMs: 5000 }), true);
  for (const tail of ["so", "because", "um", "the", "uh"]) {
    assert.equal(T.silenceNeeded(`We looked at the numbers for each city and then ${tail}`), T.LONG_SILENCE_MS, tail);
  }
  assert.equal(T.silenceNeeded("We looked at retention, activation, and the funnel,"), T.LONG_SILENCE_MS);
});

test("a very short start gets the longer wait", () => {
  assert.equal(T.silenceNeeded("Okay so first"), T.LONG_SILENCE_MS);
  assert.equal(T.shouldEndTurn({ text: "Hmm, let me think.", silentForMs: 4000 }), false);
});

test("silence before you say anything never ends the turn", () => {
  assert.equal(T.shouldEndTurn({ text: "", silentForMs: 60000 }), false);
  assert.equal(T.shouldEndTurn({ text: null, silentForMs: 60000, heardSomething: false }), false);
});

test("holding to think stops the clock", () => {
  assert.equal(T.shouldEndTurn({ text: FINISHED, silentForMs: 30000, holding: true }), false);
});

test("recording for Whisper uses sound, with a 3.5 second wait", () => {
  assert.equal(T.shouldEndTurn({ text: null, silentForMs: 3400, heardSomething: true }), false);
  assert.equal(T.shouldEndTurn({ text: null, silentForMs: 3500, heardSomething: true }), true);
});

test("the pause meter fills with the quiet and is empty while holding or before you speak", () => {
  assert.equal(T.pauseProgress({ text: FINISHED, silentForMs: 1500 }), 0.5);
  assert.equal(T.pauseProgress({ text: FINISHED, silentForMs: 9000 }), 1);
  assert.equal(T.pauseProgress({ text: FINISHED, silentForMs: 1500, holding: true }), 0);
  assert.equal(T.pauseProgress({ text: "", silentForMs: 1500 }), 0);
});

test("replies are spoken sentence by sentence, tiny pieces joined on", () => {
  assert.deepEqual(T.splitSentences("Okay. What was the result? And how did you measure it?"),
    ["Okay. What was the result?", "And how did you measure it?"]);
  assert.deepEqual(T.splitSentences("We saw a 2.5% lift. Why?"), ["We saw a 2.5% lift.", "Why?"]); // no split inside 2.5
  assert.deepEqual(T.splitSentences("Let me stop you there for a moment. Which user would you start with?"),
    ["Let me stop you there for a moment.", "Which user would you start with?"]);
  assert.deepEqual(T.splitSentences(""), []);
});

test("barge-in: your words stop the interviewer, its own echo does not", () => {
  const said = "Tell me about a time you disagreed with an engineer about what to build.";
  assert.equal(T.isBargeIn("sorry can I", said), true);
  assert.equal(T.isBargeIn("disagreed with an engineer", said), false);
  assert.equal(T.isBargeIn("um", said), false); // one word is not enough
});

test("timing gaps come from the moments on the page clock", () => {
  const g = T.gaps({ speech_end: 1000, turn_end: 2500, text_ready: 2510, reply_ready: 3400, first_audio: 3650 });
  assert.deepEqual(g, { wait: 1500, to_text: 10, reply: 890, to_audio: 250, total: 2650 });
  assert.deepEqual(T.gaps({ text_ready: 10, reply_ready: 900 }), { reply: 890 });
});
