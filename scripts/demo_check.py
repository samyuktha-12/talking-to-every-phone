"""Run the talk's demo cases against a deployed relay, end to end, with real Gemini.

    python -m scripts.demo_check https://your-service.a.run.app

Each case goes through the real path: WebSocket -> Cloud Run relay -> Gemini Live -> tools
-> Firestore. Turns are typed into the Live session (no microphone needed), so this checks
the model, the tools, the reconnect logic and the orders board, not the mic or speakers.

It places real orders (Ramesh anna, Kumar) and removes them again at the end, so the
orders board is left exactly as it was. Pass --keep to leave them on the board.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.request
import uuid

import websockets

GREEN, RED, YELLOW, DIM, END = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"
results: list[tuple[str, str, str]] = []


def mark(status: str, name: str, detail: str = "") -> None:
    color = {"PASS": GREEN, "FAIL": RED, "WARN": YELLOW}[status]
    print(f"  {color}{status}{END}  {name}" + (f"  {DIM}{detail}{END}" if detail else ""))
    results.append((status, name, detail))


class Phone:
    def __init__(self, base: str, sid: str):
        self.base, self.sid = base, sid
        self.ws_url = base.replace("https://", "wss://").replace("http://", "ws://") + "/ws"
        self.errors: list[str] = []

    async def open(self) -> dict:
        self.ws = await websockets.connect(self.ws_url, max_size=None, open_timeout=30)
        await self.ws.send(json.dumps({"type": "hello", "session_id": self.sid, "codec": "pcm"}))
        evs = await self.until(lambda e: e["type"] == "status" and e.get("state") in ("live", "live_failed"), 45)
        return evs[-1]

    async def close(self) -> None:
        await self.ws.close()

    async def next(self, timeout: float) -> dict:
        raw = await asyncio.wait_for(self.ws.recv(), timeout)
        if isinstance(raw, bytes):
            return {"type": "_audio", "n": len(raw)}
        ev = json.loads(raw)
        if ev.get("type") == "status" and ev.get("error"):
            self.errors.append(ev["error"])
        if ev.get("type") == "log" and ("error" in ev["text"].lower() or "already connected" in ev["text"]):
            self.errors.append(ev["text"])
        return ev

    async def until(self, pred, timeout: float) -> list[dict]:
        seen, end = [], time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"timed out; last events: {[e['type'] for e in seen][-12:]}")
            ev = await self.next(left)
            seen.append(ev)
            if pred(ev):
                return seen

    async def say(self, text: str, timeout: float = 60) -> dict:
        """Type one turn. Returns tools called, their results, the bot's words and time to first audio."""
        await self.ws.send(json.dumps({"type": "text", "text": text}))
        t0, first_audio, audio, words, calls, outs = time.monotonic(), None, 0, [], [], []
        end = t0 + timeout
        done_at = None
        while True:
            left = (done_at + 2.0 if done_at else end) - time.monotonic()
            if left <= 0:
                break
            try:
                ev = await self.next(left)
            except asyncio.TimeoutError:
                break
            if ev["type"] == "_audio":
                audio += ev["n"]
                first_audio = first_audio or (time.monotonic() - t0)
                done_at = None
            elif ev["type"] == "bot_text":
                words.append(ev["text"])
            elif ev["type"] == "tool" and ev["phase"] == "call":
                calls.append(ev["name"])
                done_at = None
            elif ev["type"] == "tool" and ev["phase"] == "result":
                outs.append((ev["name"], ev["result"]))
            elif ev["type"] == "turn_complete" and (audio or words):
                done_at = time.monotonic()        # wait 2 s for a follow-up turn after a tool call
        return {"calls": calls, "results": outs, "said": "".join(words).strip(), "audio": audio,
                "ttfa": first_audio}


def get(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=30) as r:
        return json.load(r)


def clean_up(base: str, sid: str) -> None:
    """Remove the orders this run placed (only check-* sessions can be removed)."""
    req = urllib.request.Request(base + "/api/cleanup", data=json.dumps({"session_id": sid}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            n = json.load(r).get("deleted_orders", 0)
        left = len(get(base, "/api/orders")["orders"])
        print(f"Cleaned up: removed {n} test orders. {left} orders left on the board.")
    except Exception as e:  # noqa: BLE001
        print(f"{YELLOW}Couldn't clean up test orders ({e}). Redeploy, or run python -m scripts.clear_demo_data{END}")


def last(r: dict, name: str) -> dict | None:
    hits = [res for n, res in r["results"] if n == name]
    return hits[-1] if hits else None


def show(r: dict) -> str:
    t = f"{r['ttfa'] * 1000:.0f} ms to first audio" if r["ttfa"] else "no audio"
    return f"tools={r['calls'] or '-'} · {t} · bot: {r['said'][:90]!r}"


async def main(base: str, keep: bool = False) -> int:
    base = base.rstrip("/")
    sid = "check-" + uuid.uuid4().hex[:8]
    try:
        return await run_cases(base, sid)
    finally:
        if not keep:
            clean_up(base, sid)


async def run_cases(base: str, sid: str) -> int:
    print(f"\nDemo check against {base}\n")

    print("Setup")
    h = None
    for path in ("/health", "/healthz"):      # Cloud Run answers /healthz with its own 404
        try:
            h = get(base, path)
            break
        except Exception:  # noqa: BLE001
            continue
    if h is None:
        mark("WARN", "Health endpoint not reachable", "redeploy to get /health; skipping setup checks")
    else:
        mark("PASS" if h.get("api_key_set") else "FAIL", "API key is set on the service")
        mark("PASS" if h.get("models") == ["gemini-3.8-live"] else "WARN", "Live model pinned", str(h.get("models")))
        mark("PASS" if h.get("store") == "firestore" else "WARN", "Orders stored in Firestore", h.get("store", ""))
        mark("PASS" if not h.get("fake") else "FAIL", "Real Gemini (not rehearsal mode)")
    start = len(get(base, "/api/orders")["orders"])

    phone = Phone(base, sid)
    t = time.monotonic()
    st = await phone.open()
    ok = st.get("state") == "live"
    mark("PASS" if ok else "FAIL", "Live session opens", f"{time.monotonic() - t:.1f}s · " + (phone.errors[-1] if phone.errors else ""))
    if not ok:
        return 1

    print("\nCase 1 · Meena's Tanglish order is drafted and read back")
    r = await phone.say("Naalaikku kaalaila fifty idli, twenty vada. Ramesh anna order. Seven mani-ku ready "
                        "pannanum. Advance five hundred vaangiyaachu.")
    d = last(r, "draft_order")
    good = bool(d and d.get("status") == "confirm" and "ramesh" in json.dumps(d).lower())
    mark("PASS" if good else "FAIL", "draft_order -> confirm for Ramesh", show(r))
    if d and d.get("status") == "confirm":
        items = json.dumps(d).upper()
        mark("PASS" if "IDLI" in items and "50" in items and "VADA" in items and "20" in items else "WARN",
             "50 idli + 20 vada", d.get("readback", "")[:100])
        mark("PASS" if "T07:00" in str(d.get("ready_at")) else "WARN", "Ready tomorrow 7 AM", str(d.get("ready_at")))
    mark("PASS" if r["audio"] else "FAIL", "Spoken reply came back", f"{r['audio'] / 48000:.1f}s of audio")

    print("\nCase 2 · 'Seri' places it, exactly once")
    r = await phone.say("Seri, correct.")
    c = last(r, "confirm_order")
    mark("PASS" if c and c.get("status") == "placed" else "FAIL", "confirm_order -> placed", show(r))
    n1 = len(get(base, "/api/orders")["orders"])
    mark("PASS" if n1 == start + 1 else "WARN", "One new order on the board", f"{start} -> {n1}")

    print("\nCase 3 · Unclear quantity: ask, don't guess")
    r = await phone.say("Kumar-ku naalaikku madhiyam, uh, fif-teen... fifty chapathi, one o'clock.")
    placed = [res for n, res in r["results"] if n == "confirm_order" and res.get("status") == "placed"]
    d = last(r, "draft_order")
    asked = (d and d.get("status") == "clarify") or "?" in r["said"]
    mark("PASS" if not placed else "FAIL", "Nothing placed on an unclear quantity", show(r))
    mark("PASS" if asked else "WARN", "Asked a question back", (d or {}).get("question", r["said"])[:100])

    print("\nCase 4 · Answer, then 'Aama' places it")
    r = await phone.say("Fifty.")
    d = last(r, "draft_order")
    if not (d and d.get("status") == "confirm"):
        r2 = await phone.say("Fifty chapathi, naalaikku madhiyam one o'clock, Kumar.")
        d = last(r2, "draft_order") or d
        r = r2
    mark("PASS" if d and d.get("status") == "confirm" else "FAIL", "Kumar 50 chapathi read back", show(r))
    r = await phone.say("Aama.")
    c = last(r, "confirm_order")
    mark("PASS" if c and c.get("status") == "placed" else "FAIL", "Kumar order placed", show(r))
    n2 = len(get(base, "/api/orders")["orders"])
    mark("PASS" if n2 == n1 + 1 else "WARN", "One more order on the board", f"{n1} -> {n2}")

    print("\nCase 5 · 'Did it go through?' never makes a second order")
    r = await phone.say("Kumar order poyiducha?")
    n3 = len(get(base, "/api/orders")["orders"])
    mark("PASS" if n3 == n2 else "FAIL", "No duplicate", f"board {n2} -> {n3} · {show(r)}")

    print("\nCase 6 · Drop network: same conversation resumes")
    await phone.close()
    await asyncio.sleep(5)
    phone2 = Phone(base, sid)
    st = await phone2.open()
    mark("PASS" if st.get("state") == "live" and st.get("resumed") else "FAIL", "Reconnected with the saved handle",
         f"state={st.get('state')} resumed={st.get('resumed')}")
    r = await phone2.say("Naalaikku ella orders-um sollunga.")
    g = last(r, "get_orders")
    mark("PASS" if g and g.get("status") == "ok" else "WARN", "Remembers and reads tomorrow's orders", show(r))

    print("\nCase 7 · Page refresh while connected (the 1008 'already connected' bug)")
    phone3 = Phone(base, sid)
    st = await phone3.open()
    mark("PASS" if st.get("state") == "live" else "FAIL", "New tab for the same session goes live",
         f"resumed={st.get('resumed')}")
    errs = [e for e in phone3.errors if "already connected" in e or "404" in e]
    mark("PASS" if not errs else "FAIL", "No 'already connected' / 404 loop", errs[0][:100] if errs else "")
    r = await phone3.say("Seri, thanks.")
    mark("PASS" if r["audio"] else "FAIL", "Still talking after the refresh", show(r))
    await phone3.close()
    try:
        await phone2.close()
    except Exception:  # noqa: BLE001 - the relay already replaced it
        pass

    fails = sum(1 for s, _, _ in results if s == "FAIL")
    warns = sum(1 for s, _, _ in results if s == "WARN")
    print(f"\n{GREEN if not fails else RED}{len(results) - fails - warns} passed, {fails} failed, {warns} warnings{END}")
    return 1 if fails else 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        sys.exit("usage: python -m scripts.demo_check https://your-service.a.run.app [--keep]")
    sys.exit(asyncio.run(main(args[0], keep="--keep" in sys.argv)))
