// Meena's phone. It does as little as possible:
// capture the mic, encode Opus, play what comes back through a small jitter buffer,
// flush instantly on barge-in, and keep recording while the network is gone.
// The right-hand dashboard is for the audience: meters and the key events.
import { TTFAMeter } from './ttfa.js';

const $ = id => document.getElementById(id);
const params = new URLSearchParams(location.search);
const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};

const hasWebCodecs = 'AudioEncoder' in window && 'AudioDecoder' in window;
let codec = params.get('codec') || (hasWebCodecs ? 'opus' : 'pcm');
if (codec === 'opus' && !hasWebCodecs) codec = 'pcm';
let sessionId = params.get('session') || store.get('sessionId') || crypto.randomUUID();
store.set('sessionId', sessionId);

const JITTER_S = 0.1;            // ~100 ms playback buffer, as on the slide
const MAX_PENDING = 1500;        // 30 s of 20 ms frames kept while offline

let ws = null, started = false, muted = false, simOffline = false, fallbackMode = false;
let failures = 0, profile = 'normal', userSpeaking = false;
let capCtx, playCtx, encoder, decoder, encTs = 0, decTs = 0;
let playHead = 0, newTurn = true;
const sources = new Set();
const pending = [];
let bytesUp = 0, bytesDown = 0;
const ttfa = new TTFAMeter();

// Echo guard: on stage the bot plays through the venue speakers and the mic hears it.
// While the bot is speaking, only frames clearly louder than the echo get through (so she can
// still interrupt by speaking up); the rest are sent as silence so Gemini doesn't barge in on itself.
let echoGuard = store.get('echoGuard') !== 'off';
let echoLevel = 0.01;
function guard(f32, rms) {
  if (!echoGuard || !botPlaying()) return { frame: f32, voiced: true };
  echoLevel = 0.97 * echoLevel + 0.03 * rms;               // how loud the speaker echo is right now
  const gate = Math.max(0.04, echoLevel * 3);
  if (rms >= gate) return { frame: f32, voiced: true };     // real voice over the echo: let it through
  return { frame: new Float32Array(f32.length), voiced: false };
}

// ================================================================== phone UI
function setStatus(cls, text) { const el = $('status'); el.className = 'state ' + cls; el.querySelector('span').textContent = text; }

let lastRole = null, lastBubble = null;
function chat(role, text) {
  const hello = document.querySelector('.hello'); if (hello) hello.remove();
  if (role === lastRole && lastBubble && role !== 'sys') { lastBubble.textContent += text; }
  else {
    lastBubble = document.createElement('div');
    lastBubble.className = 'msg ' + role; lastBubble.textContent = text.trimStart();
    $('chat').appendChild(lastBubble); lastRole = role;
  }
  $('chat').scrollTop = $('chat').scrollHeight;
}
function sys(text, tone = '') { chat('sys ' + tone, text); lastRole = null; }

function updateSignal() {
  const offline = simOffline || !navigator.onLine;
  const level = offline ? 0 : { 'normal': 4, 'slow-3g': 1, '4g-venue': 3, 'hotspot': 3 }[profile] ?? 4;
  [...$('bars').querySelectorAll('rect')].forEach((r, i) => r.classList.toggle('off', i >= level));
  const label = offline ? 'Offline' : { 'normal': '4G', 'slow-3g': '3G', '4g-venue': 'Wi-Fi', 'hotspot': '4G' }[profile];
  $('netLabel').textContent = label; $('netLabel').classList.toggle('bad', offline || profile === 'slow-3g');
  $('bars').style.display = offline ? 'none' : '';
}
function tickClock() { $('clock').textContent = new Date().toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', hour12: false }); }
tickClock(); setInterval(tickClock, 10000);

// ================================================================== dashboard: what just happened
// Only the moments worth pointing at. The latest one is the spotlight; earlier ones form a quiet timeline.
const TAG = { blue: 'Tool layer', red: 'Barge-in', yellow: 'Network', green: 'Orders' };
let current = null;
function moment({ color, tag, title, detail = '', mono = '', kind = '' }) {
  if (current) pushTimeline(current);
  current = { color, title, detail, kind, t: new Date() };
  const sp = $('spotlight');
  sp.className = 'spotlight ' + color;
  sp.querySelector('.sp-tag').textContent = tag || TAG[color] || '';
  sp.querySelector('.sp-title').textContent = title;
  const d = sp.querySelector('.sp-detail'); d.textContent = detail;
  if (mono) { const m = document.createElement('div'); m.className = 'mono'; m.textContent = mono; d.appendChild(document.createElement('br')); d.appendChild(m); }
  void sp.offsetWidth; sp.classList.add('enter');
}
function pushTimeline(m) {
  const li = document.createElement('li');
  if (m.kind) li.dataset.kind = m.kind;
  li.innerHTML = '<span class="dot"></span><div><span class="t1"></span><span class="t2"></span></div><span class="tm"></span>';
  li.querySelector('.dot').style.background = { blue: '#4285F4', red: '#EA4335', yellow: '#F9AB00', green: '#34A853' }[m.color] || '#C4C7C5';
  li.querySelector('.t1').textContent = m.title;
  li.querySelector('.t2').textContent = m.detail;
  li.querySelector('.tm').textContent = m.t.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  const tl = $('timeline'); tl.prepend(li);
  while (tl.children.length > 30) tl.lastChild.remove();
}

const itemsText = items => Array.isArray(items)
  ? items.map(i => `${i.qty} ${String(i.item).toLowerCase()}`).join(', ')
  : Object.entries(items || {}).map(([k, v]) => `${v} ${k.toLowerCase()}`).join(', ');
const fmtWhen = iso => new Date(iso).toLocaleString('en-IN', { weekday: 'short', hour: 'numeric', minute: '2-digit', timeZone: 'Asia/Kolkata' });

let lastCall = null;
let lastLiveError = null;
// Once Gemini connects, earlier connection errors are noise: remove them from the stage.
function clearLiveErrors() {
  document.querySelectorAll('#timeline li[data-kind="live-error"]').forEach(li => li.remove());
  if (current && current.kind === 'live-error') {
    current = null;
    const sp = $('spotlight');
    sp.className = 'spotlight idle';
    sp.querySelector('.sp-tag').textContent = 'Live';
    sp.querySelector('.sp-title').textContent = 'Connected to Gemini';
    sp.querySelector('.sp-detail').textContent = 'Go ahead, place an order.';
  }
}
function onTool(m) {
  if (m.phase === 'call') { lastCall = m; return; }          // calls stay in the log; results are the story
  const r = m.result || {};
  const said = lastCall && lastCall.args && lastCall.args.when ? `“${lastCall.args.when}”` : '';
  switch (r.status) {
    case 'clarify':
      moment({ color: 'yellow', tag: 'Clarify', title: r.question, detail: 'Asked one narrow question instead of guessing.' }); break;
    case 'confirm':
      moment({ color: 'blue', tag: 'Tool layer', title: `${r.customer} · ${itemsText(r.items)}`,
        detail: `Heard ${said || 'the time'}, normalized on the server, read back before placing.`, mono: `ready_at = ${r.ready_at}` }); break;
    case 'placed':
      moment({ color: 'green', tag: 'Order placed', title: r.summary, detail: 'Confirmed by voice. Saved once.' }); refreshOrders(r.order_id); break;
    case 'already_placed':
      moment({ color: 'green', tag: 'Idempotency', title: 'Duplicate blocked', detail: 'Same intent, same key. The retry got the stored result. No second order.' }); break;
    case 'updated':
      moment({ color: 'green', tag: 'Order updated', title: r.summary, detail: 'Added once, keyed by intent.' }); refreshOrders(r.order_id); break;
    case 'already_applied':
      moment({ color: 'green', tag: 'Idempotency', title: 'Duplicate add blocked', detail: r.question || '' }); break;
    case 'ok':
      break;
    default:
      moment({ color: 'red', tag: 'Tool error', title: m.name, detail: r.message || JSON.stringify(r) });
  }
}

function log(text, cls = '') {
  const el = $('log'); const line = document.createElement('div');
  const t = new Date().toLocaleTimeString([], { hour12: false });
  const a = document.createElement('span'); a.className = 't'; a.textContent = t + ' ';
  const b = document.createElement('span'); b.className = cls; b.textContent = text;
  line.append(a, b); el.appendChild(line); el.scrollTop = el.scrollHeight;
}

// ================================================================== start / mic
$('mic').onclick = async () => {
  if (!started) { try { await start(); } catch (e) { $('micLabel').textContent = 'Mic blocked: ' + e.message; } return; }
  muted = !muted;
  $('mic').classList.toggle('muted', muted);
};

async function start() {
  $('micLabel').textContent = 'Starting…';
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
  });
  capCtx = new AudioContext();
  await capCtx.audioWorklet.addModule('capture-worklet.js');
  const src = capCtx.createMediaStreamSource(stream);
  const node = new AudioWorkletNode(capCtx, 'capture-16k');
  const sink = capCtx.createGain(); sink.gain.value = 0;      // keep the graph pulling, silently
  src.connect(node); node.connect(sink); sink.connect(capCtx.destination);
  node.port.onmessage = e => onFrame(e.data);

  playCtx = new AudioContext({ sampleRate: 24000 });
  await playCtx.resume();
  if (codec === 'opus' && !(await opusWorks())) {          // e.g. Safari: AudioEncoder exists, Opus may not
    codec = 'pcm';
    $('codec').value = 'pcm';
    log('Opus not supported in this browser; sending raw PCM', 'warn');
  }
  setupCodec();
  started = true;
  $('mic').classList.add('on');
  connect();
}

async function opusWorks() {
  try {
    const e = await AudioEncoder.isConfigSupported({ codec: 'opus', sampleRate: 16000, numberOfChannels: 1, bitrate: 20000 });
    const d = await AudioDecoder.isConfigSupported({ codec: 'opus', sampleRate: 24000, numberOfChannels: 1 });
    return !!(e.supported && d.supported);
  } catch { return false; }
}

function setupCodec() {
  if (codec !== 'opus') return;
  encoder = new AudioEncoder({
    output: chunk => { const b = new ArrayBuffer(chunk.byteLength); chunk.copyTo(b); sendAudio(b); },
    error: e => log('encoder error: ' + e.message, 'warn'),
  });
  encoder.configure({ codec: 'opus', sampleRate: 16000, numberOfChannels: 1, bitrate: 20000 });
  setupDecoder();
}

function setupDecoder() {
  decoder = new AudioDecoder({
    output: ad => {
      const f = new Float32Array(ad.numberOfFrames);
      ad.copyTo(f, { planeIndex: 0, format: 'f32-planar' });
      schedule(f, ad.sampleRate);
      ad.close();
    },
    error: e => log('decoder error: ' + e.message, 'warn'),
  });
  decoder.configure({ codec: 'opus', sampleRate: 24000, numberOfChannels: 1 });
}

function onFrame(f32) {
  let sum = 0; for (let i = 0; i < f32.length; i++) sum += f32[i] * f32[i];
  const rms = Math.sqrt(sum / f32.length);
  const g = guard(f32, rms);
  f32 = g.frame;
  userSpeaking = ttfa.frame(g.voiced ? rms : 0, performance.now(), botPlaying()) && !muted;
  $('mic').classList.toggle('speaking', userSpeaking);
  if (muted || fallbackMode) return;
  if (codec === 'opus') {
    const ad = new AudioData({ format: 'f32', sampleRate: 16000, numberOfFrames: f32.length,
                               numberOfChannels: 1, timestamp: encTs, data: f32 });
    encTs += 20000;
    encoder.encode(ad); ad.close();
  } else {
    const i16 = new Int16Array(f32.length);
    for (let i = 0; i < f32.length; i++) i16[i] = Math.max(-32768, Math.min(32767, f32[i] * 32767));
    sendAudio(i16.buffer);
  }
}

function sendAudio(buf) {
  if (ws && ws.readyState === 1 && !simOffline) {
    while (pending.length) { const p = pending.shift(); ws.send(p); bytesUp += p.byteLength; }
    ws.send(buf); bytesUp += buf.byteLength;
  } else {
    pending.push(buf);
    if (pending.length > MAX_PENDING) pending.shift();
  }
}

// ================================================================== socket
let reconnectTimer = null;
function connect() {
  if (simOffline || fallbackMode) return;
  clearTimeout(reconnectTimer); reconnectTimer = null;
  // Only one socket at a time. A second socket with the same session makes the relay
  // replace the first, whose close would schedule yet another reconnect: a ping-pong loop.
  if (ws && ws.readyState <= 1) { ws.onclose = null; ws.onmessage = null; ws.close(); }
  const url = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws';
  const sock = new WebSocket(url);
  ws = sock;
  sock.binaryType = 'arraybuffer';
  sock.onopen = () => {
    if (sock !== ws) return;
    sock.send(JSON.stringify({ type: 'hello', session_id: sessionId, codec }));
    const n = pending.length;
    failures = 0;
    $('fallbackBanner').classList.add('hidden');
    $('netBanner').classList.add('hidden');
    setStatus('live', 'Connected');
    if (n * 0.02 >= 0.5) {
      moment({ color: 'yellow', tag: 'Network', title: 'Back online', detail: `Replayed ${(n * 0.02).toFixed(1)} s of what she said while offline, in order.` });
      sys('Back online · sending what you said', 'good');
      log(`reconnected; sending ${(n * 0.02).toFixed(1)} s of buffered audio`, 'warn');
    }
  };
  sock.onmessage = ev => { if (sock === ws) (typeof ev.data === 'string' ? onEvent(JSON.parse(ev.data)) : onAudio(ev.data)); };
  sock.onclose = ev => {
    if (sock !== ws) return;               // an old socket we already replaced
    if (ev.code === 4000) return;          // the relay replaced this connection with a newer one
    if (!started || fallbackMode) return;
    if (simOffline) return;
    failures++;
    setStatus('reconnecting', 'Reconnecting');
    log(`socket closed; retry ${failures}`, 'warn');
    if (failures === 1) moment({ color: 'yellow', tag: 'Network', title: 'Connection lost', detail: 'Reconnecting. The mic keeps recording on the phone.' });
    if (failures >= 3) {
      $('fallbackBanner').classList.remove('hidden');
      if (failures === 3) moment({ color: 'red', tag: 'Fallback', title: 'Live voice keeps failing', detail: 'Offering the next rung: text and one tap.' });
    }
    reconnectTimer = setTimeout(connect, Math.min(500 * 2 ** failures, 8000));
  };
}

function onEvent(m) {
  switch (m.type) {
    case 'hello_ack':
      sessionId = m.session_id; store.set('sessionId', sessionId);
      log(`connected · session ${sessionId.slice(0, 8)} · ${m.model} · ${m.codec}`);
      break;
    case 'status':
      if (m.state === 'live') {
        lastLiveError = null;
        clearLiveErrors();
        setStatus('live', m.resumed ? 'Live · resumed' : 'Live');
        if (m.resumed) {
          moment({ color: 'green', tag: 'Session', title: 'Resumed with the saved handle', detail: 'New connection, same conversation. Nothing forgotten.' });
          sys('Same conversation, resumed', 'good');
        }
      }
      if (m.state === 'live_reconnecting') {
        setStatus('reconnecting', 'Connecting to Gemini');
        if (m.error && m.error !== lastLiveError) {
          lastLiveError = m.error;
          moment({ color: 'red', tag: 'Gemini connection', title: "Can't open the Live session", detail: m.error, kind: 'live-error' });
        }
      }
      if (m.state === 'live_failed') $('fallbackBanner').classList.remove('hidden');
      break;
    case 'event':
      if (m.kind === 'goaway') moment({ color: 'yellow', tag: 'Session', title: 'GoAway from Gemini', detail: 'Planned reconnect with the saved handle.' });
      break;
    case 'tool': onTool(m); break;
    case 'log': log(m.text, m.text.startsWith('tool') ? 'tool' : (/GoAway|interrupt|replayed|error/.test(m.text) ? 'warn' : '')); break;
    case 'flush': flush(); break;
    case 'turn_complete': newTurn = true; lastRole = null; break;
    case 'user_text': chat('user', m.text); break;
    case 'bot_text': chat('bot', m.text); break;
    case 'orders_changed': refreshOrders(); break;
  }
}

// ================================================================== playback
function onAudio(buf) {
  bytesDown += buf.byteLength;
  if (codec === 'opus') {
    decoder.decode(new EncodedAudioChunk({ type: 'key', timestamp: decTs, data: buf }));
    decTs += 20000;
  } else {
    const i16 = new Int16Array(buf); const f = new Float32Array(i16.length);
    for (let i = 0; i < i16.length; i++) f[i] = i16[i] / 32768;
    schedule(f, 24000);
  }
}

function schedule(f32, rate) {
  const now = playCtx.currentTime;
  const b = playCtx.createBuffer(1, f32.length, rate);
  b.copyToChannel(f32, 0);
  const s = playCtx.createBufferSource();
  s.buffer = b; s.connect(playCtx.destination);
  let at = playHead;
  if (at < now + 0.02) at = now + JITTER_S;           // start of a burst: small jitter buffer
  if (newTurn) {
    newTurn = false;
    const v = ttfa.firstAudio(performance.now() + (at - now) * 1000, profile);
    if (v != null) showTTFA(v);
  }
  s.start(at);
  playHead = at + b.duration;
  sources.add(s); s.onended = () => sources.delete(s);
}

function botPlaying() { return playCtx && playHead > playCtx.currentTime; }

// Barge-in: drop everything queued, instantly. Skip this and the bot talks over her.
function flush() {
  const queued = Math.max(0, playHead - (playCtx ? playCtx.currentTime : 0));
  for (const s of sources) { try { s.stop(); } catch { /* already done */ } }
  sources.clear(); playHead = 0; newTurn = true;
  if (codec === 'opus' && decoder) { try { decoder.reset(); decoder.configure({ codec: 'opus', sampleRate: 24000, numberOfChannels: 1 }); } catch { setupDecoder(); } }
  const ms = ttfa.flushed(performance.now(), profile);
  if (ms != null) { $('barge').textContent = ms; bump('barge'); }
  moment({ color: 'red', tag: 'Barge-in', title: ms != null ? `Quiet in ${ms} ms` : 'Stopped talking',
    detail: `She talked over it. ${queued.toFixed(1)} s of queued reply dropped on the phone.` });
  lastRole = null;
}

// ================================================================== meters
function bump(id) { const m = $(id); m.classList.remove('ph'); m.classList.remove('pulse'); void m.offsetWidth; m.classList.add('pulse'); }
function showTTFA(v) {
  $('ttfa').textContent = v; bump('ttfa');
  const s = ttfa.stats('ttfa');
  if (s) $('ttfaStats').textContent = `P50 ${s.p50} · P95 ${s.p95} · n=${s.n}`;
}
setInterval(() => {
  $('kbpsUp').textContent = (bytesUp * 8 / 1000).toFixed(0);
  $('kbpsDown').textContent = (bytesDown * 8 / 1000).toFixed(0);
  bytesUp = 0; bytesDown = 0;
  const buffered = (pending.length * 0.02).toFixed(1);
  $('buffered').textContent = buffered;
  if (simOffline || (started && !fallbackMode && (!ws || ws.readyState !== 1))) {
    const nb = $('netBanner'); nb.classList.remove('hidden');
    nb.textContent = simOffline || !navigator.onLine ? `No network · still recording (${buffered} s)` : `Reconnecting… your words are safe (${buffered} s)`;
  }
}, 1000);
setInterval(() => {
  const speaking = botPlaying();
  $('wave').classList.toggle('on', !!speaking);
  if (!started) return;
  $('micLabel').textContent = fallbackMode ? '' : muted ? 'Muted · tap to unmute'
    : simOffline ? 'Offline · still recording' : speaking ? 'Speaking… talk over me anytime'
    : userSpeaking ? 'Listening…' : 'Listening';
}, 120);

$('profile').onchange = e => { profile = e.target.value; updateSignal(); log(`network profile: ${profile}`); };
$('codec').onchange = e => {
  const u = new URL(location.href); u.searchParams.set('codec', e.target.value); u.searchParams.set('session', sessionId);
  location.href = u.toString();
};
$('export').onclick = () => {
  const blob = new Blob([ttfa.exportJSONL()], { type: 'application/x-ndjson' });
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob);
  a.download = `ttfa-${new Date().toISOString().slice(0, 16)}.jsonl`; a.click();
};

// ================================================================== failure drills
let dropTimer = null;
$('drop').onclick = () => {
  if (!started || simOffline) return;
  simOffline = true; updateSignal();
  if (ws) ws.close();
  setStatus('offline', 'Offline');
  moment({ color: 'red', tag: 'Network', title: 'Network dropped', detail: 'Still recording on the phone. Nothing she says is lost.' });
  sys('No network · still recording', 'bad');
  log('network dropped (simulated) for 5 s; mic keeps recording', 'warn');
  clearTimeout(reconnectTimer);
  dropTimer = setTimeout(() => { simOffline = false; updateSignal(); connect(); }, 5000);
};
window.addEventListener('offline', () => { updateSignal(); setStatus('offline', 'Offline'); moment({ color: 'red', tag: 'Network', title: 'Network dropped', detail: 'Still recording on the phone.' }); });
window.addEventListener('online', () => {
  updateSignal(); log('browser back online');
  if (started && !fallbackMode && !simOffline && (!ws || ws.readyState > 1)) connect();
  drainQueue();
});

// ================================================================== orders board
let lastOrders = null;
async function refreshOrders(highlightId) {
  try {
    const r = await fetch('/api/orders'); const { orders } = await r.json();
    const el = $('orders'); el.innerHTML = '';
    $('orderCount').textContent = orders.length;
    if (!orders.length) { el.innerHTML = '<li class="empty">No orders yet</li>'; }
    const next = {};
    for (const o of orders) {
      const key = JSON.stringify(o.items);
      next[o.order_id] = key;
      const isNew = lastOrders && !(o.order_id in lastOrders);
      const changed = lastOrders && lastOrders[o.order_id] !== key;
      const li = document.createElement('li');
      if (changed || o.order_id === highlightId) li.className = 'flash';
      li.innerHTML = '<div><div class="o-name"><span></span></div><div class="o-items"></div></div><div class="o-right"><span class="o-when"></span><div class="o-adv"></div></div>';
      li.querySelector('.o-name span').textContent = o.customer;
      if (isNew) { const dot = document.createElement('i'); dot.className = 'o-new'; li.querySelector('.o-name').appendChild(dot); }
      li.querySelector('.o-items').textContent = Object.entries(o.items).map(([k, v]) => `${v} ${k.toLowerCase()}`).join(' · ');
      li.querySelector('.o-when').textContent = fmtWhen(o.ready_at);
      li.querySelector('.o-adv').textContent = o.advance_inr ? `₹${o.advance_inr} advance` : '';
      el.appendChild(li);
    }
    lastOrders = next;
  } catch { /* offline; try later */ }
}
refreshOrders(); setInterval(refreshOrders, 3000);

// ================================================================== fallback ladder (rungs 2 to 4), inside the phone
let pendingDraft = null;
$('goFallback').onclick = () => enterFallback();
function enterFallback() {
  fallbackMode = true;
  if (ws) ws.close();
  $('dock').classList.add('hidden'); $('fbDock').classList.remove('hidden');
  $('fallbackBanner').classList.add('hidden'); $('netBanner').classList.add('hidden');
  setStatus('buffering', 'Text + tap');
  moment({ color: 'yellow', tag: 'Fallback', title: 'Stepped down to text and one tap', detail: 'Speech recognition on the phone, Gemini over text, same tools.' });
  sys('Switched to text + tap', 'warn');
}
$('backToLive').onclick = () => {
  fallbackMode = false; failures = 0;
  $('fbDock').classList.add('hidden'); $('dock').classList.remove('hidden');

  if (started) connect(); else setStatus('idle', 'Tap mic');
};
$('fbSend').onclick = () => { const t = $('fbText').value.trim(); if (t) { $('fbText').value = ''; sendFallback(t); } };
$('fbText').onkeydown = e => { if (e.key === 'Enter') $('fbSend').click(); };
$('asr').onclick = () => {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { sys('Speech recognition not available here. Type instead.', 'warn'); return; }
  const r = new SR(); r.lang = $('asrLang').value; r.interimResults = false;
  r.onresult = e => sendFallback(e.results[0][0].transcript);
  r.onerror = e => log('speech recognition: ' + e.error, 'warn');
  r.onend = () => $('asr').classList.remove('listening');
  $('asr').classList.add('listening'); r.start();
};

async function sendFallback(text) {
  chat('user', text); lastRole = null;
  try {
    const r = await fetch('/fallback/turn', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, text }) });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const out = await r.json();
    for (const t of out.tools || []) { onTool({ phase: 'call', name: t.name, args: t.args }); onTool({ phase: 'result', name: t.name, result: t.result }); }
    chat('bot', out.reply); lastRole = null;
    speak(out.reply);
    pendingDraft = out.draft;
    $('fbConfirmWrap').classList.toggle('hidden', !pendingDraft);
    if (pendingDraft) $('fbReadback').textContent = pendingDraft.readback;
    refreshOrders();
  } catch (e) {
    queue(text);
  }
}
$('fbConfirm').onclick = async () => {
  if (!pendingDraft) return;
  const r = await fetch('/fallback/confirm', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: sessionId, draft_id: pendingDraft.draft_id }) });
  const out = await r.json();
  onTool({ phase: 'result', name: 'confirm_order', result: out });
  sys(out.status === 'placed' ? 'Order placed ✓' : out.status === 'already_placed' ? 'Already placed ✓' : 'Could not place', out.status.includes('placed') ? 'good' : 'bad');
  pendingDraft = null; $('fbConfirmWrap').classList.add('hidden'); refreshOrders(out.order_id);
};
function speak(text) {
  if (!('speechSynthesis' in window)) return;
  const u = new SpeechSynthesisUtterance(text); u.lang = $('asrLang').value; speechSynthesis.speak(u);
}

// Rung 4: no network at all -> queue on the phone, send when signal returns.
function queue(text) {
  const q = JSON.parse(store.get('fbQueue') || '[]'); q.push({ text, at: Date.now() });
  store.set('fbQueue', JSON.stringify(q));
  $('fbQueue').textContent = `${q.length} queued · sends when online`;
  moment({ color: 'yellow', tag: 'Fallback', title: 'Queued on the phone', detail: 'Sends automatically when the network is back.' });
}
async function drainQueue() {
  const q = JSON.parse(store.get('fbQueue') || '[]'); if (!q.length) return;
  store.set('fbQueue', '[]'); $('fbQueue').textContent = '';
  for (const item of q) await sendFallback(item.text);
}

// ================================================================== log drawer
const toggleLog = () => $('drawer').classList.toggle('open');
$('logToggle').onclick = toggleLog; $('logClose').onclick = toggleLog;
window.addEventListener('keydown', e => { if (e.key.toLowerCase() === 'l' && document.activeElement.tagName !== 'INPUT') toggleLog(); });

// ================================================================== echo guard toggle
function showEcho() { $('echoState').textContent = echoGuard ? 'On' : 'Off'; $('echoState').classList.toggle('off', !echoGuard); }
$('echo').onclick = () => { echoGuard = !echoGuard; store.set('echoGuard', echoGuard ? 'on' : 'off'); showEcho(); log('echo guard ' + (echoGuard ? 'on' : 'off')); };
showEcho();

// ================================================================== init
(function init() {
  $('codec').value = codec;
  $('kbpsHint').textContent = codec === 'opus' ? 'raw PCM: 256' : 'this is raw PCM';
  updateSignal();
  if (!hasWebCodecs) log('WebCodecs not available: using raw PCM. Use Chrome or Edge for Opus.', 'warn');
  if (params.get('fallback') === '1') enterFallback();
})();
