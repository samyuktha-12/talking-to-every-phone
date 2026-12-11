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
SILENCE_MS = int(os.environ.get("VAD_SILENCE_MS", "800"))     # Tamil speakers pause mid-sentence
START_SENS = os.environ.get("VAD_START", "HIGH")               # HIGH = easy barge-in on stage
END_SENS = os.environ.get("VAD_END", "LOW")                    # LOW = don't cut her off early
VOICE = os.environ.get("GEMINI_VOICE")                         # optional prebuilt voice name
MAX_BUFFER_FRAMES = 1500                                       # 30 s of 20 ms frames


class GoAwayReconnect(Exception):
    pass


def build_config(handle: str | None) -> types.LiveConnectConfig:
    speech = None
    if VOICE:
        speech = types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE)))
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        system_instruction=SYSTEM_PROMPT,
        tools=[types.Tool(function_declarations=[types.FunctionDeclaration(**d) for d in DECLARATIONS])],
        input_audio_transcription=types.AudioTranscriptionConfig(),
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
    """Real Gemini Live API. Uses GEMINI_API_KEY, or Vertex via GOOGLE_GENAI_USE_VERTEXAI=true."""

    def __init__(self):
        from google import genai
        self.client = genai.Client()

    def connect(self, config):
        return self.client.aio.live.connect(model=LIVE_MODEL, config=config)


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
        reader = asyncio.create_task(self.phone_reader())
        failures = 0
        try:
            while not self.closed:
                try:
                    await self._one_connection()
                    failures = 0
                except GoAwayReconnect:
                    failures = 0
                    await self.log("GoAway received -> reconnecting with saved handle")
                    await self.send_json({"type": "event", "kind": "goaway"})
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    if self.closed:
                        break
                    failures += 1
                    await self.log(f"Live connection error ({type(e).__name__}: {e}); retry {failures}")
                    await self.send_json({"type": "status", "state": "live_reconnecting", "failures": failures})
                    if failures >= 3:
                        await self.send_json({"type": "status", "state": "live_failed",
                                              "hint": "step down to fallback"})
                    await asyncio.sleep(min(0.5 * 2 ** failures, 8))
                if reader.done():
                    break
        finally:
            self.closed = True
            reader.cancel()

    async def _one_connection(self) -> None:
        handle = await asyncio.to_thread(self.store.get_handle, self.sid)
        async with self.connector.connect(build_config(handle)) as session:
            self.session = session
            await self.send_json({"type": "status", "state": "live", "resumed": bool(handle)})
            await self.log(("resumed session with saved handle " + handle[:10] + "...") if handle
                           else f"new Live session ({LIVE_MODEL})")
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

    async def send_realtime_input(self, *, audio):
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
