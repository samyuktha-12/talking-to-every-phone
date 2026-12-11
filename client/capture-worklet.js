// Mic capture on the audio thread: downsample to 16 kHz and emit 20 ms frames (320 samples).
class Capture16k extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000;   // e.g. 48000 / 16000 = 3
    this.pos = 0; this.acc = 0; this.n = 0;
    this.frame = new Float32Array(320); this.idx = 0;
  }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) {
      this.acc += ch[i]; this.n++; this.pos += 1;
      if (this.pos >= this.ratio) {               // box-filter decimation
        this.pos -= this.ratio;
        this.frame[this.idx++] = this.acc / this.n;
        this.acc = 0; this.n = 0;
        if (this.idx === 320) {
          this.port.postMessage(this.frame.slice(0));
          this.idx = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor('capture-16k', Capture16k);
