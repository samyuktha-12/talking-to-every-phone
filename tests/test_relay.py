"""End-to-end relay tests against the fake Live session (no API key needed)."""
import importlib
import json
import os

import numpy as np
import pytest
from fastapi.testclient import TestClient

from relay.opus import OpusDecoder, OpusEncoder


def test_opus_roundtrip():
    t = np.arange(24000) / 24000
    pcm = (np.sin(2 * np.pi * 440 * t) * 8000).astype("<i2").tobytes()
    enc = OpusEncoder()
    packets = enc.encode(pcm) + enc.flush_partial()
    kbps = sum(map(len, packets)) * 8 / 1000
    assert len(packets) == 50 and kbps < 64          # vs 384 kbps of raw 24 kHz PCM
    dec = OpusDecoder(16000)
    out = b"".join(dec.decode(p) for p in packets)
    assert abs(len(out) // 2 - 16000) < 400


@pytest.fixture()
def client():
    os.environ["RELAY_FAKE_LIVE"] = "1"
    import relay.main as m
    importlib.reload(m)
    from tools.store import MemoryStore, set_store
    set_store(MemoryStore())
    return TestClient(m.app)


def speech_frames(seconds=1.0, silence=1.2):
    frames = []
    t = np.arange(320) / 16000
    for i in range(int(seconds * 50)):
        frames.append((np.sin(2 * np.pi * 300 * (t + i * 0.02)) * 9000).astype("<i2").tobytes())
    frames += [np.zeros(320, "<i2").tobytes()] * int(silence * 50)
    return frames


def read_until(ws, pred, limit=400):
    seen = []
    for _ in range(limit):
        m = ws.receive()
        if m.get("text"):
            ev = json.loads(m["text"])
            seen.append(ev)
            if pred(ev):
                return seen
        elif m.get("bytes"):
            seen.append({"type": "_audio", "n": len(m["bytes"])})
    raise AssertionError(f"never saw expected event; got {[e['type'] for e in seen][-20:]}")


def test_full_turn_and_resume(client):
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "hello", "session_id": "test-sess", "codec": "pcm"}))
        ack = json.loads(ws.receive_text())
        assert ack["type"] == "hello_ack"
        first = read_until(ws, lambda e: e["type"] == "status")
        assert first[-1]["resumed"] is False
        for f in speech_frames():
            ws.send_bytes(f)
        seen = read_until(ws, lambda e: e["type"] == "turn_complete")
        types_ = [e["type"] for e in seen]
        assert "_audio" in types_ and "user_text" in types_ and "bot_text" in types_
        assert any(e["type"] == "tool" and e["phase"] == "result" and e["result"]["status"] == "confirm" for e in seen)
    # phone reconnects with the same session id -> Live session resumes with the saved handle
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "hello", "session_id": "test-sess", "codec": "pcm"}))
        json.loads(ws.receive_text())
        st = read_until(ws, lambda e: e["type"] == "status")
        assert st[-1]["resumed"] is True


def test_opus_codec_path(client):
    enc = OpusEncoder(rate=16000, bitrate=20000)
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "hello", "session_id": "opus-sess", "codec": "opus"}))
        assert json.loads(ws.receive_text())["codec"] == "opus"
        for f in speech_frames():
            for pkt in enc.encode(f):
                ws.send_bytes(pkt)
        seen = read_until(ws, lambda e: e["type"] == "turn_complete")
        audio = [e for e in seen if e["type"] == "_audio"]
        assert audio and max(e["n"] for e in audio) < 400     # Opus packets, not raw PCM chunks


def test_barge_in_flush(client):
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "hello", "session_id": "barge", "codec": "pcm"}))
        json.loads(ws.receive_text())
        for f in speech_frames():
            ws.send_bytes(f)
        read_until(ws, lambda e: e["type"] == "bot_text")
        for f in speech_frames(seconds=0.6, silence=0):        # talk over the bot
            ws.send_bytes(f)
        seen = read_until(ws, lambda e: e["type"] == "flush")
        assert seen[-1]["type"] == "flush"


def test_live_failure_reason_reaches_phone(monkeypatch):
    """A rejected key or model must show a readable reason, not just 'Reconnecting'."""
    os.environ.pop("RELAY_FAKE_LIVE", None)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    import relay.main as m
    importlib.reload(m)
    with TestClient(m.app).websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "hello", "session_id": "nokey", "codec": "pcm"}))
        json.loads(ws.receive_text())
        seen = read_until(ws, lambda e: e["type"] == "status" and e.get("error"))
        assert "GEMINI_API_KEY is not set" in seen[-1]["error"]


def test_explain_error_model_fallback():
    from relay.live import explain_error
    msg, model_problem = explain_error(Exception("models/gemini-x is not found for API version v1beta"))
    assert model_problem
    msg, model_problem = explain_error(Exception("server rejected WebSocket connection: HTTP 404"))
    assert model_problem, msg
    msg, model_problem = explain_error(Exception("API key not valid. Please pass a valid API key."))
    assert "API key" in msg and not model_problem


def test_connector_walks_candidates():
    from relay.live import LIVE_CANDIDATES, GenaiConnector
    c = GenaiConnector()
    seen = [c.candidate]
    while c.next_model():
        seen.append(c.candidate)
    assert seen == LIVE_CANDIDATES and len(seen) >= 4


def test_session_conflict_is_not_a_model_problem():
    from relay.live import explain_error, is_session_conflict
    e = Exception("1008 None. BidiGenerateContent session is already connected to an existing client")
    assert is_session_conflict(e)
    assert explain_error(e)[1] is False


def test_phone_disconnect_closes_upstream(client):
    """A refresh must close the old Gemini session, or resuming its handle fails with 1008."""
    import relay.main as m
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "hello", "session_id": "refresh", "codec": "pcm"}))
        json.loads(ws.receive_text())
        read_until(ws, lambda e: e["type"] == "status")
    import time
    for _ in range(50):
        if "refresh" not in m.ACTIVE:
            break
        time.sleep(0.05)
    assert "refresh" not in m.ACTIVE


def test_cleanup_only_removes_test_sessions(client):
    from tools.store import get_store
    s = get_store()
    s.put_order({"id": "o1", "session_id": "check-abc", "ready_at": "2026-12-13T07:00:00+05:30"})
    s.put_order({"id": "o2", "session_id": "real-user", "ready_at": "2026-12-13T08:00:00+05:30"})
    assert client.post("/api/cleanup", json={"session_id": "real-user"}).status_code == 403
    assert client.post("/api/cleanup", json={"session_id": "check-abc"}).json() == {"deleted_orders": 1}
    assert [o["id"] for o in s.list_orders()] == ["o2"]
