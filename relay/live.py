"""Live API loop: barge-in, resume, GoAway.

One LiveBridge per phone WebSocket. It owns one Gemini Live session at a
time and reconnects it (with the saved resumption handle) whenever the
server sends GoAway or the connection drops. The four messages that matter:

  server_content.interrupted   -> tell the phone to FLUSH its audio buffer
  session_resumption_update    -> save the new handle (Firestore)
  tool_call                    -> run tools here, server-side
  go_away                      -> reconnect with the saved handle
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import time
from contextlib import asynccontextmanager

from google.genai import types

from tools.orders import DECLARATIONS, SYSTEM_PROMPT, dispatch
from tools.store import get_store

from .opus import OpusDecoder, OpusEncoder

log = logging.getLogger("relay.live")

LIVE_MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.8-live")
# If the first model is rejected (not found / not available to this key), try the next one.
LIVE_MODELS = [m.strip() for m in os.environ.get("GEMINI_LIVE_MODELS", f"{LIVE_MODEL},gemini-4-live").split(",") if m.strip()]
LIVE_MODELS = list(dict.fromkeys(LIVE_MODELS))
# Some Live models are served on v1alpha rather than the SDK's default; try both before giving up.
API_VERSIONS = [v.strip() for v in os.environ.get("GEMINI_API_VERSIONS", "v1alpha,default").split(",") if v.strip()]
LIVE_CANDIDATES = [(m, v) for v in API_VERSIONS for m in LIVE_MODELS]


def explain_error(e: Exception) -> tuple[str, bool]:
    """Turn a Live API failure into one human sentence. Returns (message, model_problem)."""
    raw = f"{type(e).__name__}: {e}"
    low = raw.lower()
    if "already connected" in low:
        return "Gemini still had this session's previous connection open. Reopening it.", False
    if "prepayment credits" in low or "credits are depleted" in low or "billing" in low:
        return "The key's project has no Gemini credits left. Top up in AI Studio or use a free-tier key.", False
    if "missing key" in low or "no api key" in low:
        return "GEMINI_API_KEY is not set in the terminal that runs the relay.", False
    if "api key" in low or "api_key" in low or "permission" in low or "unauthenticated" in low or "401" in low or "403" in low:
        return "API key rejected. Check GEMINI_API_KEY (aistudio.google.com/apikey).", False
    # Gemini also closes with 1008 for other policy errors, so 1008 alone is not "model not found".
    if ("not found" in low or "not supported" in low or "unknown model" in low or "is not available" in low
            or "http 404" in low or " 404" in low):
        return "Gemini doesn't know this model on this API version (HTTP 404).", True
    if "quota" in low or "429" in low or "resource_exhausted" in low or "rate limit" in low or "rate_limit" in low:
        return (f"Quota or rate limit hit ({raw[:120]}). Close other tabs running the demo; "
                "each tab holds its own Gemini session."), False
    if "getaddrinfo" in low or "name resolution" in low or "connection refused" in low or "timed out" in low or "ssl" in low:
        return f"Can't reach Gemini from this network ({raw[:120]}).", False
    return raw[:220], False
SILENCE_MS = int(os.environ.get("VAD_SILENCE_MS", "800"))     # Tamil speakers pause mid-sentence
START_SENS = os.environ.get("VAD_START", "HIGH")               # HIGH = easy barge-in on stage
END_SENS = os.environ.get("VAD_END", "LOW")                    # LOW = don't cut her off early
VOICE = os.environ.get("GEMINI_VOICE")                         # optional prebuilt voice name
MAX_BUFFER_FRAMES = 1500                                       # 30 s of 20 ms frames


class GoAwayReconnect(Exception):
    pass


def is_session_conflict(e: Exception) -> bool:
    """Gemini allows one client per Live session: resuming a handle that is still open fails with 1008."""
    return "already connected" in str(e).lower()


LANGS = [c.strip() for c in os.environ.get("TRANSCRIBE_LANGS", "ta-IN,en-IN").split(",") if c.strip()]
VOCAB = ["idli", "vada", "dosa", "poori", "pongal", "chapathi", "upma", "parotta", "naalaikku", "innaikku",
         "kaalaila", "madhiyam", "saayangaalam", "raathiri", "mani", "advance", "seri", "aama", "vendaam",
         "Ramesh anna", "Selvi akka", "Kumar", "Lakshmi amma", "Pollachi", "Meena"]
_hints_ok = os.environ.get("TRANSCRIBE_HINTS", "1") == "1"


def _transcription(hints: bool) -> types.AudioTranscriptionConfig:
    if not hints:
        return types.AudioTranscriptionConfig()
    return types.AudioTranscriptionConfig(language_codes=LANGS or None, custom_vocabulary=VOCAB)


def build_config(handle: str | None) -> types.LiveConnectConfig:
    speech = None
    if VOICE:
        speech = types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE)))
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        system_instruction=SYSTEM_PROMPT,
        tools=[types.Tool(function_declarations=[types.FunctionDeclaration(**d) for d in DECLARATIONS])],
        input_audio_transcription=_transcription(_hints_ok),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        session_resumption=types.SessionResumptionConfig(handle=handle),
        context_window_compression=types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow()),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                start_of_speech_sensitivity=getattr(types.StartSensitivity, f"START_SENSITIVITY_{START_SENS}"),
                end_of_speech_sensitivity=getattr(types.EndSensitivity, f"END_SENSITIVITY_{END_SENS}"),
                prefix_padding_ms=200,
                silence_duration_ms=SILENCE_MS,
            )),
        speech_config=speech,
    )


class GenaiConnector:
    """Real Gemini Live API. Uses GEMINI_API_KEY, or Vertex via GOOGLE_GENAI_USE_VERTEXAI=true.

    Walks LIVE_CANDIDATES (model x API version) when Gemini says the model isn't there,
    and sticks with the first one that works.
    """

    def __init__(self):
        self.clients: dict = {}
        self.i = 0

    @property
    def candidate(self) -> tuple[str, str]:
        return LIVE_CANDIDATES[self.i % len(LIVE_CANDIDATES)]

    @property
    def model(self) -> str:
        m, v = self.candidate
        return m if v == "default" else f"{m} ({v})"

    def next_model(self) -> str | None:
        if self.i + 1 < len(LIVE_CANDIDATES):
            self.i += 1
            return self.model
        return None

    def _client(self, version: str):
        if version not in self.clients:
            if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
                    or os.environ.get("GOOGLE_GENAI_USE_VERTEXAI")):
                raise RuntimeError("Missing key: GEMINI_API_KEY is not set")
            from google import genai
            self.clients[version] = (genai.Client() if version == "default"
                                     else genai.Client(http_options={"api_version": version}))
        return self.clients[version]

    def connect(self, config):
        model, version = self.candidate
        return self._client(version).aio.live.connect(model=model, config=config)


class LiveBridge:
    def __init__(self, ws, session_id: str, codec: str, connector, store=None):
        self.ws = ws
        self.sid = session_id
        self.codec = codec                       # "opus" or "pcm"
        self.connector = connector
        self.store = store or get_store()
        self.session = None
        self.pending: collections.deque[bytes] = collections.deque(maxlen=MAX_BUFFER_FRAMES)
        self.closed = False
        self.decoder = OpusDecoder() if codec == "opus" else None
        self.encoder = OpusEncoder() if codec == "opus" else None
        self.bytes_up = 0
        self.bytes_down = 0
        self._send_lock = asyncio.Lock()
        self._reader: asyncio.Task | None = None
        self._live: asyncio.Task | None = None
        self._done = asyncio.Event()
        self._used_handle = False

    # -------------------------------------------------------- phone side
    async def send_json(self, obj: dict) -> None:
        if self.closed:
            return
        try:
            async with self._send_lock:
                await self.ws.send_text(json.dumps(obj))
        except Exception:  # noqa: BLE001 - phone went away
            self.closed = True

    async def send_audio(self, data: bytes) -> None:
        if self.closed:
            return
        try:
            async with self._send_lock:
                await self.ws.send_bytes(data)
            self.bytes_down += len(data)
        except Exception:  # noqa: BLE001
            self.closed = True

    async def log(self, text: str) -> None:
        log.info("[%s] %s", self.sid[:8], text)
        await self.send_json({"type": "log", "t": time.time(), "text": text})

    async def phone_reader(self) -> None:
        """Audio from the phone. Buffered while the Live session reconnects."""
        try:
            while not self.closed:
                msg = await self.ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data is not None:
                    self.bytes_up += len(data)
                    pcm = self.decoder.decode(data) if self.decoder else data
                    if pcm:
                        await self._to_live(pcm)
                elif msg.get("text"):
                    ctl = json.loads(msg["text"])
                    if ctl.get("type") == "ping":
                        await self.send_json({"type": "pong", "t": ctl.get("t")})
                    elif ctl.get("type") == "text" and ctl.get("text"):
                        # Typed turn into the same Live session (used by scripts/demo_check.py).
                        if self.session is not None:
                            await self.session.send_realtime_input(text=str(ctl["text"])[:2000])
        finally:
            self.closed = True

    async def _to_live(self, pcm: bytes) -> None:
        if self.session is None:
            self.pending.append(pcm)
            return
        try:
            await self.session.send_realtime_input(audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))
        except Exception:  # noqa: BLE001 - session is going away; keep her words
            self.pending.append(pcm)

    async def _drain_pending(self, session) -> None:
        n = len(self.pending)
        while self.pending:
            pcm = self.pending.popleft()
            await session.send_realtime_input(audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))
        if n:
            await self.log(f"replayed {n * 20 / 1000:.1f}s of audio buffered during reconnect")
            await self.send_json({"type": "event", "kind": "replayed", "seconds": round(n * 0.02, 1)})

    # -------------------------------------------------------- live side
    async def run(self) -> None:
        """Run until the phone goes away, then close the Gemini session too.

        The Live loop spends most of its time waiting inside session.receive(), so it
        would never notice the phone leaving. Cancelling it exits the
        `async with connect(...)` block, which closes the upstream connection. Without
        this, a refresh resumes a handle that Gemini still holds open, and Gemini
        rejects it with 1008 "already connected" forever.
        """
        self._reader = asyncio.create_task(self.phone_reader())
        self._live = asyncio.create_task(self._live_loop())
        try:
            await asyncio.wait({self._reader, self._live}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.closed = True
            for t in (self._reader, self._live):
                t.cancel()
            await asyncio.gather(self._reader, self._live, return_exceptions=True)
            self.session = None
            self._done.set()

    async def stop(self) -> None:
        """Called when the same session id connects again: shut this bridge (and its upstream) first."""
        self.closed = True
        for t in (self._reader, self._live):
            if t:
                t.cancel()
        if self._reader is not None:
            try:
                await asyncio.wait_for(self._done.wait(), 5)
            except asyncio.TimeoutError:
                log.warning("[%s] old bridge did not stop within 5 s", self.sid[:8])
        try:
            await self.ws.close(code=4000)
        except Exception:  # noqa: BLE001 - usually already gone
            pass

    async def _live_loop(self) -> None:
        failures = 0
        conflicts = 0
        dropped_handle = False
        while not self.closed:
            try:
                await self._one_connection()
                failures = conflicts = 0
            except GoAwayReconnect:
                failures = 0
                await self.log("GoAway received -> reconnecting with saved handle")
                await self.send_json({"type": "event", "kind": "goaway"})
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if self.closed:
                    break
                if is_session_conflict(e):
                    # The previous upstream for this handle is still open (it may be closing right now).
                    # Retry once with the handle, then drop it and start fresh: retrying forever never works.
                    conflicts += 1
                    if conflicts == 1:
                        await self.log("Gemini says this session is still connected; retrying in 1 s")
                        await asyncio.sleep(1)
                    else:
                        await asyncio.to_thread(self.store.save_handle, self.sid, None)
                        await self.log("session still held by an old connection; starting a fresh Live session")
                        await self.send_json({"type": "event", "kind": "fresh_session"})
                    continue
                reason, model_problem = explain_error(e)
                if self._used_handle and not dropped_handle and "key" not in reason.lower() and "credits" not in reason.lower():
                    # A stale or invalid resumption handle can fail with 'not found' / 1008 too.
                    # Don't blame the model: forget the handle once and open a fresh session.
                    dropped_handle = True
                    await asyncio.to_thread(self.store.save_handle, self.sid, None)
                    await self.log(f"resume failed ({type(e).__name__}: {str(e)[:120]}); starting a fresh Live session")
                    await self.send_json({"type": "event", "kind": "fresh_session"})
                    continue
                failures += 1
                log.warning("Live connection failed: %r", e)
                await self.log(f"Live connection error ({type(e).__name__}: {e}); retry {failures}")
                global _hints_ok
                low = str(e).lower()
                if _hints_ok and ("language_codes" in low or "custom_vocabulary" in low or "unknown name" in low
                                  or "invalid argument" in low or "1007" in low and "transcription" in low):
                    _hints_ok = False             # server didn't accept transcription hints: run without them
                    await self.log("transcription hints not accepted; continuing without them")
                    failures = 0
                    continue
                if model_problem and hasattr(self.connector, "next_model"):
                    nxt = self.connector.next_model()
                    if nxt:                       # quietly try the next model; no error on screen yet
                        await self.log(f"switching Live model to {nxt}")
                        failures = 0
                        continue
                await self.send_json({"type": "status", "state": "live_reconnecting", "failures": failures,
                                      "error": reason})
                if failures >= 3:
                    await self.send_json({"type": "status", "state": "live_failed",
                                          "hint": "step down to fallback"})
                await asyncio.sleep(min(0.5 * 2 ** failures, 8))

    async def _one_connection(self) -> None:
        handle = await asyncio.to_thread(self.store.get_handle, self.sid)
        self._used_handle = bool(handle)
        async with self.connector.connect(build_config(handle)) as session:
            self.session = session
            await self.send_json({"type": "status", "state": "live", "resumed": bool(handle)})
            model = getattr(self.connector, "model", LIVE_MODEL)
            await self.log(("resumed session with saved handle " + handle[:10] + "...") if handle
                           else f"new Live session ({model})")
            await self._drain_pending(session)
            try:
                while not self.closed:
                    got_any = False
                    async for msg in session.receive():   # yields one model turn, then returns
                        got_any = True
                        await self._handle(msg, session)
                    if not got_any:
                        raise ConnectionError("Live session closed")
            finally:
                self.session = None

    async def _handle(self, msg: types.LiveServerMessage, session) -> None:
        sc = msg.server_content
        if sc:
            if sc.model_turn and sc.model_turn.parts:
                for part in sc.model_turn.parts:
                    if part.inline_data and part.inline_data.data:
                        pcm24 = part.inline_data.data
                        if self.encoder:
                            for pkt in self.encoder.encode(pcm24):
                                await self.send_audio(pkt)
                        else:
                            await self.send_audio(pcm24)
            if sc.interrupted:                    # 1. Meena talked over us
                if self.encoder:
                    self.encoder.reset()
                await self.send_json({"type": "flush"})
                await self.log("interrupted -> flush sent to phone")
            if sc.input_transcription and sc.input_transcription.text:
                await self.send_json({"type": "user_text", "text": sc.input_transcription.text})
            if sc.output_transcription and sc.output_transcription.text:
                await self.send_json({"type": "bot_text", "text": sc.output_transcription.text})
            if sc.turn_complete:
                if self.encoder:
                    for pkt in self.encoder.flush_partial():
                        await self.send_audio(pkt)
                await self.send_json({"type": "turn_complete"})

        upd = msg.session_resumption_update        # 2. survive the next drop
        if upd and upd.new_handle and upd.resumable is not False:
            await asyncio.to_thread(self.store.save_handle, self.sid, upd.new_handle)
            await self.send_json({"type": "handle_saved"})

        if msg.tool_call:                          # 3. tools run server-side
            responses = []
            for fc in msg.tool_call.function_calls or []:
                args = dict(fc.args or {})
                short = json.dumps(args, ensure_ascii=False)
                await self.log(f"tool_call {fc.name} {short[:140]}")
                await self.send_json({"type": "tool", "phase": "call", "name": fc.name, "args": args})
                result = await asyncio.to_thread(dispatch, fc.name, args, self.sid)
                await self.log(f"tool_result {fc.name} -> {result.get('status')}")
                await self.send_json({"type": "tool", "phase": "result", "name": fc.name, "result": result})
                responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result))
            await session.send_tool_response(function_responses=responses)
            await self.send_json({"type": "orders_changed"})

        if msg.go_away:                            # 4. reconnect and resume
            raise GoAwayReconnect(str(msg.go_away.time_left))


# ------------------------------------------------------------------ fake Live
FAKE_SCRIPT = [
    ("Naalaikku kaalaila fifty idli, twenty vada. Ramesh anna order. Seven mani-ku ready pannanum. Advance five hundred vaangiyaachu.",
     ("draft_order", {"customer": "Ramesh anna", "items": [{"item": "IDLI", "qty": 50}, {"item": "VADA", "qty": 20}],
                      "when": "naalaikku kaalaila seven mani", "advance_inr": 500}),
     "{readback}"),
    ("Seri, correct.", ("confirm_order", {"draft_id": "{draft_id}"}), "Done! Ramesh anna order note pannitten."),
    ("Kumar-ku naalaikku madhiyam, uh, fif-teen... fifty chapathi, one o'clock.",
     ("draft_order", {"customer": "Kumar", "items": [{"item": "CHAPATHI", "qty": 50}],
                      "when": "naalaikku madhiyam one o'clock", "heard_clearly": False}),
     "{question}"),
    ("Fifty.", ("draft_order", {"customer": "Kumar", "items": [{"item": "CHAPATHI", "qty": 50}],
                                "when": "naalaikku madhiyam one o'clock"}), "{readback}"),
    ("Aama.", ("confirm_order", {"draft_id": "{draft_id}"}), "Seri, Kumar order placed."),
    ("Kumar order poyiducha?", ("confirm_order", {"draft_id": "{draft_id}"}), "Aama, already placed. Pudhusa onnum podala."),
    ("Naalaikku ella orders-um sollunga.", ("get_orders", {"day": "naalaikku"}),
     "Naalaikku rendu orders: Ramesh anna 50 idli 20 vada, Kumar 50 chapathi."),
]


class FakeConnector:
    """RELAY_FAKE_LIVE=1: rehearse without an API key.

    Plays a scripted Meena conversation through the REAL tools (draft, clarify,
    confirm, duplicate blocked, read orders). Replies are a synthetic tone, but
    Opus, flush on barge-in, resumption handles and reconnects are all real.
    FAKE_GOAWAY_S=20 also sends a GoAway every 20 seconds.
    """

    def __init__(self):
        self.n = 0
        self.turn = 0            # shared across reconnects, so a resumed session continues the script
        self.memory: dict = {}

    @asynccontextmanager
    async def connect(self, config):
        self.n += 1
        s = FakeSession(self, self.n)
        task = asyncio.create_task(s.brain())
        try:
            yield s
        finally:
            task.cancel()


class FakeSession:
    def __init__(self, owner, n):
        import numpy as np
        self.np = np
        self.owner = owner
        self.n = n
        self.q: asyncio.Queue = asyncio.Queue()
        self.voiced_ms = 0
        self.silent_ms = 0
        self.speaking = False
        self.cancel_reply = False
        self.handle_i = 0
        self.goaway_s = float(os.environ.get("FAKE_GOAWAY_S", "0"))
        self.t0 = time.time()
        self.tool_done = asyncio.Event()

    async def send_realtime_input(self, *, audio=None, text=None):
        if text is not None:                      # a typed turn: answer it like a spoken one
            asyncio.create_task(self.reply())
            return
        a = self.np.frombuffer(audio.data, dtype="<i2").astype(float)
        rms = float(self.np.sqrt((a ** 2).mean())) if len(a) else 0.0
        ms = len(a) / 16
        if rms > 500:
            self.voiced_ms += ms
            self.silent_ms = 0
            if self.speaking and self.voiced_ms > 200:
                self.cancel_reply = True
        else:
            self.silent_ms += ms

    async def send_tool_response(self, *, function_responses):
        for fr in function_responses if isinstance(function_responses, list) else [function_responses]:
            r = fr.response or {}
            for k in ("draft_id", "readback", "question"):
                if r.get(k):
                    self.owner.memory[k] = r[k]
            if r.get("status") == "clarify":
                self.owner.memory["readback"] = None
        self.tool_done.set()

    async def receive(self):
        while True:
            msg = await self.q.get()
            yield msg
            if msg.server_content and msg.server_content.turn_complete:
                return

    def _msg(self, **kw):
        return types.LiveServerMessage(**kw)

    async def brain(self):
        await self.q.put(self._msg(session_resumption_update=types.LiveServerSessionResumptionUpdate(
            new_handle=f"fake-handle-{self.n}-0", resumable=True)))
        while True:
            await asyncio.sleep(0.05)
            if self.goaway_s and time.time() - self.t0 > self.goaway_s:
                await self.q.put(self._msg(go_away=types.LiveServerGoAway(time_left="5s")))
                await self.q.put(self._msg(server_content=types.LiveServerContent(turn_complete=True)))
                return
            if self.voiced_ms > 300 and self.silent_ms > SILENCE_MS:
                self.voiced_ms = 0
                await self.reply()

    async def reply(self):
        np = self.np
        ct = types.LiveServerContent
        said, (tool, args), answer = FAKE_SCRIPT[self.owner.turn % len(FAKE_SCRIPT)]
        self.owner.turn += 1
        await self.q.put(self._msg(server_content=ct(input_transcription=types.Transcription(text=said))))
        args = {k: (v.format(**{x: y or "" for x, y in self.owner.memory.items()}) if isinstance(v, str) and "{" in v else v)
                for k, v in args.items()}
        self.tool_done.clear()
        await self.q.put(self._msg(tool_call=types.LiveServerToolCall(function_calls=[
            types.FunctionCall(id=f"fake-{self.owner.turn}", name=tool, args=args)])))
        try:
            await asyncio.wait_for(self.tool_done.wait(), 5)
        except asyncio.TimeoutError:
            pass
        mem = {k: (v or "") for k, v in self.owner.memory.items()}
        text = answer.format(readback=mem.get("readback") or mem.get("question") or "Seri.",
                             question=mem.get("question", ""), draft_id="")
        self.speaking, self.cancel_reply = True, False
        await self.q.put(self._msg(server_content=ct(output_transcription=types.Transcription(text=text))))
        for i in range(60):                               # 2.4 s of 'speech' in 40 ms chunks
            if self.cancel_reply:
                await self.q.put(self._msg(server_content=ct(interrupted=True)))
                self.speaking = False
                await self.q.put(self._msg(server_content=ct(turn_complete=True)))
                return
            t = (np.arange(960) + i * 960) / 24000
            f = 220 + 60 * np.sin(2 * np.pi * 1.5 * t)
            pcm = (np.sin(2 * np.pi * f * t) * 6000 * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t))).astype("<i2")
            await self.q.put(self._msg(server_content=ct(model_turn=types.Content(parts=[
                types.Part(inline_data=types.Blob(data=pcm.tobytes(), mime_type="audio/pcm;rate=24000"))]))))
            await asyncio.sleep(0.04)
        self.speaking = False
        self.handle_i += 1
        await self.q.put(self._msg(session_resumption_update=types.LiveServerSessionResumptionUpdate(
            new_handle=f"fake-handle-{self.n}-{self.handle_i}", resumable=True)))
        await self.q.put(self._msg(server_content=ct(turn_complete=True)))


def make_connector():
    return FakeConnector() if os.environ.get("RELAY_FAKE_LIVE") == "1" else GenaiConnector()
