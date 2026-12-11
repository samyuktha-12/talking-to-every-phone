// Time-to-first-audio meter: the metric that matters.
// From the moment Meena stops speaking to the moment she hears the first sound back.
// Also measures barge-in stop time: from when she starts talking over the bot to the flush.
export class TTFAMeter {
  constructor({ threshold = 0.02, hangMs = 250 } = {}) {
    this.threshold = threshold;
    this.hangMs = hangMs;
    this.lastVoice = 0;
    this.voiced = false;
    this.waiting = false;
    this.bargeStart = 0;
    this.samples = [];   // {ts, kind: 'ttfa'|'barge', ms, profile}
  }

  // Call for every 20 ms mic frame. Returns true when the frame counts as speech.
  frame(rms, nowMs, botPlaying) {
    const v = rms > this.threshold;
    if (v) {
      if (!this.voiced && botPlaying) this.bargeStart = nowMs;
      this.voiced = true;
      this.lastVoice = nowMs;
    } else if (this.voiced && nowMs - this.lastVoice > this.hangMs) {
      this.voiced = false;
      this.waiting = true;               // she stopped talking; the clock is running
    }
    return v;
  }

  // Call with the wall-clock time the first chunk of a new bot turn will actually play.
  firstAudio(playAtMs, profile) {
    if (!this.waiting || !this.lastVoice) return null;
    this.waiting = false;
    const ms = Math.round(playAtMs - this.lastVoice);
    if (ms < 0 || ms > 15000) return null;
    this.samples.push({ ts: Date.now(), kind: 'ttfa', ms, profile });
    return ms;
  }

  flushed(nowMs, profile) {
    if (!this.bargeStart) return null;
    const ms = Math.round(nowMs - this.bargeStart);
    this.bargeStart = 0;
    if (ms < 0 || ms > 10000) return null;
    this.samples.push({ ts: Date.now(), kind: 'barge', ms, profile });
    return ms;
  }

  stats(kind = 'ttfa') {
    const xs = this.samples.filter(s => s.kind === kind).map(s => s.ms).sort((a, b) => a - b);
    if (!xs.length) return null;
    const pct = p => xs[Math.min(xs.length - 1, Math.floor(p * xs.length))];
    return { n: xs.length, p50: pct(0.5), p95: pct(0.95), last: this.samples.filter(s => s.kind === kind).at(-1).ms };
  }

  exportJSONL() {
    return this.samples.map(s => JSON.stringify(s)).join('\n') + '\n';
  }
}
