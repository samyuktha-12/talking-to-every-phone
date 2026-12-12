"""Cloud Run relay: one service serves the client and the WebSocket.

Run locally:   uvicorn relay.main:app --port 8080
Cloud Run:     see deploy.sh (--timeout=3600, --session-affinity)

Endpoints
  GET  /               the demo client
  WS   /ws             phone <-> relay <-> Gemini Live
  GET  /api/orders     orders board for the demo screen
  POST /fallback/turn  rung 2: text in, text out, same tools
  POST /fallback/confirm  rung 3: one-tap confirm
  GET  /healthz
"""
from __future__ import annotations

import json
import logging
import os
import pathlib
import uuid

from fastapi import FastAPI, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from tools.orders import _public
from tools.store import get_store

from .live import LIVE_MODEL, LIVE_MODELS, LiveBridge, make_connector

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("relay")

ROOT = pathlib.Path(__file__).resolve().parent.parent
CLIENT = ROOT / "client"

app = FastAPI(title="Talking to Every Phone")
connector = make_connector()
# One bridge (and so one upstream Gemini session) per session id on this instance.
ACTIVE: dict[str, LiveBridge] = {}


# Cloud Run's front end reserves paths ending in "z" (it answers /healthz with 404 itself),
# so /health is the one to use on Cloud Run. /healthz stays for local runs.
@app.get("/health")
@app.get("/healthz")
def healthz():
    return {"ok": True, "model": getattr(connector, "model", LIVE_MODEL), "models": LIVE_MODELS,
            "api_key_set": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")),
            "fake": os.environ.get("RELAY_FAKE_LIVE") == "1",
            "store": os.environ.get("STORE", "memory")}


@app.get("/")
def index():
    return FileResponse(CLIENT / "index.html")


@app.get("/api/orders")
def orders():
    return {"orders": [_public(o) for o in get_store().list_orders()]}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    # First message is a JSON hello: {"type":"hello","session_id":"...","codec":"opus"|"pcm"}
    hello = json.loads(await ws.receive_text())
    sid = str(hello.get("session_id") or uuid.uuid4())
    codec = "opus" if hello.get("codec") == "opus" else "pcm"
    log.info("phone connected sid=%s codec=%s", sid[:8], codec)
    old = ACTIVE.get(sid)
    if old is not None:                       # refresh or reconnect: close the old upstream BEFORE resuming
        log.info("closing previous bridge for sid=%s", sid[:8])
        await old.stop()
    bridge = LiveBridge(ws, sid, codec, connector)
    ACTIVE[sid] = bridge
    await bridge.send_json({"type": "hello_ack", "session_id": sid, "codec": codec,
                            "model": getattr(connector, "model", LIVE_MODEL)})
    try:
        await bridge.run()
    finally:
        if ACTIVE.get(sid) is bridge:
            ACTIVE.pop(sid, None)
        log.info("phone gone sid=%s up=%dB down=%dB", sid[:8], bridge.bytes_up, bridge.bytes_down)


class CleanupIn(BaseModel):
    session_id: str


@app.post("/api/cleanup")
def cleanup(body: CleanupIn):
    """Delete the orders a demo_check run placed. Only test sessions ("check-...") can be cleaned."""
    if not body.session_id.startswith("check-"):
        return JSONResponse({"error": "only check-* sessions can be cleaned up"}, status_code=403)
    return {"deleted_orders": get_store().delete_session_data(body.session_id)}


class TurnIn(BaseModel):
    session_id: str
    text: str


class ConfirmIn(BaseModel):
    session_id: str
    draft_id: str


@app.post("/fallback/turn")
async def fallback_turn(body: TurnIn):
    from fallback.text_turn import text_turn
    try:
        return await text_turn(body.session_id, body.text)
    except Exception as e:  # noqa: BLE001
        log.exception("fallback failed")
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=502)


@app.post("/fallback/confirm")
def fallback_confirm(body: ConfirmIn):
    from fallback.text_turn import tap_confirm
    return tap_confirm(body.session_id, body.draft_id)


app.mount("/", StaticFiles(directory=CLIENT), name="client")
