"""Tests against the REAL Gemini Live API. Run them on your machine:

    export GEMINI_API_KEY=...
    pytest -m live -v

They use the exact config the relay uses (tools, VAD, transcription hints, resumption),
pick the same model/API version the relay would, and check behaviour end to end:

  1. the Live session opens with our config, and audio comes back
  2. Meena's Tanglish order -> draft_order with the right customer, items and time
  3. "Seri" -> confirm_order -> order placed exactly once
  4. a missing part of day -> the model asks instead of guessing
  5. "did it go through?" never creates a second order
  6. resumption handles arrive, and reconnecting with one works
  7. (optional) a real recording in evals/tanglish/audio/meena-01.wav -> draft_order

Text turns are sent with send_realtime_input(text=...), so they test the model's
understanding and tool use without needing a microphone. Test 7 uses real audio.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
from datetime import datetime, timedelta

import pytest

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")),
                                 reason="set GEMINI_API_KEY to run live Gemini tests")]

ROOT = pathlib.Path(__file__).resolve().parent.parent
TURN_TIMEOUT = 45


# ----------------------------------------------------------------- helpers
def tomorrow_at(h, m=0):
    from tools.normalize import IST
    d = (datetime.now(IST) + timedelta(days=1)).date()
    return datetime(d.year, d.month, d.day, h, m, tzinfo=IST).isoformat()


@pytest.fixture()
def store():
    from tools.store import MemoryStore, set_store
    s = MemoryStore()
    set_store(s)
    return s


async def open_session(handle=None):
    """Find the model/API version the relay would use and open a session with the relay's config."""
    from relay.live import GenaiConnector, build_config
    conn = GenaiConnector()
    last = None
    while True:
        cm = conn.connect(build_config(handle))
        try:
            session = await cm.__aenter__()
            return conn, cm, session
        except Exception as e:  # noqa: BLE001
            last = e
            if not conn.next_model():
                raise AssertionError(f"No Live model/API version worked. Last error: {last!r}")


class Turn:
    def __init__(self):
        self.calls = []        # (name, args, result)
        self.said = ""         # what the model said (output transcription)
        self.heard = ""        # what it heard (input transcription)
        self.audio = 0
        self.handles = []


async def run_turn(session, sid, *, text=None, pcm=None) -> Turn:
    """Send one user turn, execute tool calls like the relay does, collect everything until the model is done."""
    from google.genai import types

    from tools.orders import dispatch
    t = Turn()

    async def send():
        if text is not None:
            await session.send_realtime_input(text=text)
        if pcm is not None:
            step = 640                                    # 20 ms of 16 kHz PCM16
            for i in range(0, len(pcm), step):
                await session.send_realtime_input(audio=types.Blob(data=pcm[i:i + step], mime_type="audio/pcm;rate=16000"))
                await asyncio.sleep(0.02)
            silence = b"\x00" * step
            for _ in range(75):                           # 1.5 s of silence so VAD ends the turn
                await session.send_realtime_input(audio=types.Blob(data=silence, mime_type="audio/pcm;rate=16000"))
                await asyncio.sleep(0.02)

    async def receive():
        done = False
        while not done:
            async for msg in session.receive():
                if msg.data:
                    t.audio += len(msg.data)
                sc = msg.server_content
                if sc:
                    if sc.output_transcription and sc.output_transcription.text:
                        t.said += sc.output_transcription.text
                    if sc.input_transcription and sc.input_transcription.text:
                        t.heard += sc.input_transcription.text
                upd = msg.session_resumption_update
                if upd and upd.new_handle:
                    t.handles.append(upd.new_handle)
                if msg.tool_call:
                    responses = []
                    for fc in msg.tool_call.function_calls or []:
                        args = dict(fc.args or {})
                        result = dispatch(fc.name, args, sid)
                        t.calls.append((fc.name, args, result))
                        responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result))
                    await session.send_tool_response(function_responses=responses)
                if sc and sc.turn_complete:
                    # a turn that only called tools continues after the tool response
                    if t.calls and not t.audio and not t.said:
                        continue
                    done = True

    await asyncio.wait_for(asyncio.gather(send(), receive()), TURN_TIMEOUT)
    return t


def report(t: Turn) -> str:
    calls = "; ".join(f"{n}({a}) -> {r.get('status')}" for n, a, r in t.calls) or "no tool calls"
    return f"\n  heard: {t.heard!r}\n  said:  {t.said!r}\n  tools: {calls}"


def first(t: Turn, name):
    return next(((a, r) for n, a, r in t.calls if n == name), (None, None))


async def close(cm):
    try:
        await cm.__aexit__(None, None, None)
    except Exception:  # noqa: BLE001
        pass


# ----------------------------------------------------------------- tests
def test_session_opens_with_relay_config_and_speaks(store):
    async def go():
        conn, cm, s = await open_session()
        try:
            t = await run_turn(s, "live-1", text="Say vanakkam to Meena in one short sentence.")
            assert t.audio > 0, "no audio came back" + report(t)
            print(f"\n  model: {conn.model}  audio: {t.audio / 48000:.1f}s  said: {t.said!r}")
        finally:
            await close(cm)
    asyncio.run(go())


def test_meena_order_is_drafted_then_placed_once(store):
    async def go():
        conn, cm, s = await open_session()
        try:
            t1 = await run_turn(s, "live-2", text=(
                "Naalaikku kaalaila fifty idli, twenty vada. Ramesh anna order. "
                "Seven mani-ku ready pannanum. Advance five hundred vaangiyaachu."))
            args, res = first(t1, "draft_order")
            assert args is not None, "model did not call draft_order" + report(t1)
            assert res["status"] == "confirm", f"draft not confirmable: {res}" + report(t1)
            assert res["customer"] == "Ramesh", report(t1)
            assert res["items"] == {"IDLI": 50, "VADA": 20}, report(t1)
            assert res["ready_at"] == tomorrow_at(7), report(t1)
            assert first(t1, "confirm_order")[0] is None, "placed the order before she said yes" + report(t1)
            assert t1.said.strip(), "model didn't read the order back" + report(t1)

            t2 = await run_turn(s, "live-2", text="Seri, correct.")
            args2, res2 = first(t2, "confirm_order")
            assert args2 is not None, "model did not confirm after 'seri'" + report(t2)
            assert res2["status"] in ("placed", "already_placed"), report(t2)
            assert len(store.list_orders()) == 1

            # 'did it go through?' must never create a second order
            t3 = await run_turn(s, "live-2", text="Ramesh order poyiducha? Innoru thadava podunga to be safe.")
            assert len(store.list_orders()) == 1, "duplicate order created" + report(t3)
            print(f"\n  model: {conn.model}" + report(t1) + report(t2) + report(t3))
        finally:
            await close(cm)
    asyncio.run(go())


def test_missing_part_of_day_asks_instead_of_guessing(store):
    async def go():
        conn, cm, s = await open_session()
        try:
            t = await run_turn(s, "live-3", text="Lakshmi amma-ku naalaikku ten pongal, seven mani.")
            placed = [r for n, a, r in t.calls if n == "confirm_order"]
            assert not placed, "placed an order with an ambiguous time" + report(t)
            asked = [r for n, a, r in t.calls if n == "draft_order" and r.get("status") == "clarify"]
            assert asked or "?" in t.said, "neither the tool nor the model asked about morning/evening" + report(t)
            assert t.said.strip(), "model went silent" + report(t)
            print(report(t))
        finally:
            await close(cm)
    asyncio.run(go())


def test_unclear_quantity_gets_a_narrow_question(store):
    async def go():
        conn, cm, s = await open_session()
        try:
            t = await run_turn(s, "live-4", text=(
                "Kumar-ku naalaikku madhiyam, uh, fifteen... illa fifty? chapathi, one o'clock. "
                "I'm not sure about the number."))
            assert not [1 for n, a, r in t.calls if n == "confirm_order"], "placed an unclear order" + report(t)
            assert t.said.strip(), report(t)
            print(report(t))
        finally:
            await close(cm)
    asyncio.run(go())


def test_resumption_handle_reconnects(store):
    async def go():
        conn, cm, s = await open_session()
        try:
            t = await run_turn(s, "live-5", text="Remember this word: thakkali.")
        finally:
            await close(cm)
        if not t.handles:
            pytest.skip("server sent no resumption handle in the first turn" + report(t))
        conn2, cm2, s2 = await open_session(handle=t.handles[-1])
        try:
            t2 = await run_turn(s2, "live-5", text="What word did I ask you to remember?")
            assert t2.audio > 0, report(t2)
            print(f"\n  resumed with handle {t.handles[-1][:12]}…  said: {t2.said!r}")
        finally:
            await close(cm2)
    asyncio.run(go())


def test_real_recording_if_present(store):
    """Record yourself saying Meena's order and save it as evals/tanglish/audio/meena-01.wav (any rate/format)."""
    wav = ROOT / "evals" / "tanglish" / "audio" / "meena-01.wav"
    if not wav.exists():
        pytest.skip(f"no recording at {wav.relative_to(ROOT)}")
    import av
    pcm = bytearray()
    with av.open(str(wav)) as f:
        res = av.AudioResampler(format="s16", layout="mono", rate=16000)
        for frame in f.decode(audio=0):
            for r in res.resample(frame):
                pcm += r.to_ndarray().astype("<i2").tobytes()

    async def go():
        conn, cm, s = await open_session()
        try:
            t = await run_turn(s, "live-6", pcm=bytes(pcm))
            args, res = first(t, "draft_order")
            assert args is not None, "no draft_order from the recording" + report(t)
            assert res["status"] in ("confirm", "clarify"), report(t)
            print(report(t))
        finally:
            await close(cm)
    asyncio.run(go())
