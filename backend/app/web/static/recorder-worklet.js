// Runs in the browser's audio thread: hands each block of mic samples to the page.
class AnswerRecorder extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch && ch.length) this.port.postMessage(ch.slice(0));
    return true;
  }
}
registerProcessor("answer-recorder", AnswerRecorder);
