# Talking to Every Phone

Voice AI for multilingual, low-bandwidth users with the Gemini Live API.
Demo code for the DevFest Coimbatore 2026 talk.

Meena runs a tiffin centre in Pollachi. She takes orders like this, spoken, in Tanglish, on a 4G that's really 2G:

> "Naalaikku kaalaila fifty idli, twenty vada. Ramesh anna order. Seven mani-ku ready pannanum. Advance five hundred vaangiyaachu."

This repo gets that order through: Opus on the slow link, a Cloud Run relay to the Gemini Live API, Tanglish normalized in tools (not prompts), confirmation by cost of being wrong, idempotent tool calls, reconnect with resumption handles, and a fallback ladder.

```
talking-to-every-phone/
+-- client/            # Opus capture (WebCodecs), jitter buffer, flush on interrupt
|   +-- app.js         # the phone: capture, encode, play, buffer while offline, fallback UI
|   +-- ttfa.js        # the time-to-first-audio + barge-in meter from the demo
|   +-- capture-worklet.js
+-- relay/             # Cloud Run service, --timeout=3600
|   +-- main.py        # FastAPI: serves the client, /ws, /api/orders, /fallback/*
|   +-- live.py        # Live API loop: barge-in, resume, GoAway (+ fake mode)
|   +-- opus.py        # Opus <-> PCM 16 kHz in, 24 kHz out
+-- tools/             # draft_order / confirm_order / add_items / get_orders
|   +-- normalize.py   # "naalaikku kaalaila 7 mani" -> 2026-12-13T07:00+05:30
|   +-- idempotency.py # intent keys: a retry must never cook 100 idlis
|   +-- store.py       # Firestore (Cloud Run) or memory (local)
+-- fallback/          # rung 2 (cascaded text path) and rung 3 (one-tap confirm)
+-- evals/
|   +-- tanglish/      # cases.jsonl (+ audio/<id>.wav recordings, if you add them)
|   +-- run_evals.py   # scores the tool call, not the transcript
|   +-- bench.py       # P50/P95 TTFA per network profile
+-- tests/             # pytest: tools, idempotency, Opus, relay end-to-end (fake Live)
```

## Run it locally (10 minutes)

Needs Python 3.11+ and Chrome or Edge (for WebCodecs Opus).

```bash
cd talking-to-every-phone
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 1. Rehearse with NO API key: fake Live plays a scripted Meena conversation through the REAL tools
#    (draft -> clarify 'Fifty-aa, fifteen-aa?' -> confirm -> duplicate blocked). Replies are a tone;
#    Opus, barge-in flush, resume and all meters are real.
RELAY_FAKE_LIVE=1 uvicorn relay.main:app --port 8080
# open http://localhost:8080, tap the mic, talk, try "Drop network 5 s"

# 2. The real thing
export GEMINI_API_KEY=...            # from aistudio.google.com
uvicorn relay.main:app --port 8080
# open http://localhost:8080
```

Microphone access needs `localhost` or HTTPS. To test from your phone, deploy to Cloud Run (below) or tunnel localhost over HTTPS.

Before anything else, check your key can open a Live session (prints exactly what's wrong):

```bash
python -m scripts.check_live
```

Checks:

```bash
pytest -q                          # unit + integration tests, no API key needed
pytest -m live -v -s               # against REAL Gemini (needs GEMINI_API_KEY): config, tools, clarify, idempotency, resume
python -m evals.run_evals          # offline evals of the tool layer
python -m evals.run_evals --model  # end to end through Gemini (needs GEMINI_API_KEY)
python -m evals.bench ttfa-*.jsonl # after clicking "Export metrics" in the client
```

## Deploy to Cloud Run

```bash
export PROJECT_ID=your-project
./deploy.sh
```

This enables the APIs, creates Firestore in `asia-south1`, stores your key in Secret Manager, and deploys with `--timeout=3600`, `--session-affinity` and `--min-instances=1` (no cold start on stage; set it back to 0 after the talk).

## How it maps to the talk

| Slide | Where |
|---|---|
| Reference architecture | `client/` -> `relay/main.py` -> Gemini Live, with `tools/store.py` on Firestore |
| The relay's core loop: four messages | `relay/live.py` `LiveBridge._handle` (interrupted, session_resumption_update, tool_call, go_away) |
| Measure time-to-first-audio | `client/ttfa.js`, shown live in the client; `evals/bench.py` for P50/P95 |
| 13x less data | `relay/opus.py` and the encoder in `client/app.js`; watch the Up/Down kbps meter, switch Codec to Raw PCM to compare |
| Assume it drops | `client/app.js` buffers mic audio while offline and replays it; `relay/live.py` resumes with the saved handle |
| Normalize Tanglish in tools | `tools/normalize.py`, `tools/orders.py` (`draft_order` takes the time phrase verbatim) |
| Confirm by the cost of being wrong | `draft_order` returns `clarify` with one narrow question, or a `confirm` read-back |
| A retry must never cook 100 idlis | `tools/idempotency.py` + `store.run_once` (Firestore transaction) |
| A fallback ladder | `fallback/text_turn.py` (rungs 2, 3), queue in `client/app.js` (rung 4); the client offers it after 3 failed reconnects, or open `/?fallback=1` |
| Checklist: evals | `evals/tanglish/cases.jsonl`, `evals/run_evals.py` |

## Demo run sheet (matches the speaker script)

The demo screen: Meena's phone on the left (status bar reacts to the network profile and drops), the audience dashboard on the right (time to first audio, barge-in stop, kbps, buffered seconds), a **Key events** feed that highlights the moments to point at (asked instead of guessing, normalized by the tool, order placed, duplicate blocked, barge-in flushed, network dropped, resumed), and the orders board. On a real phone the frame disappears and the app is full screen.

Before going on stage:

1. Deploy (or run locally), open the client in Chrome, tap the mic once so permissions are granted.
2. Open DevTools > Network, set up the Slow 3G preset (DevTools throttles WebSockets since Chrome 99). Keep "Drop network 5 s" visible as a backup for going offline.
3. Clear old orders by restarting the service (memory store) or deleting the `orders` collection (Firestore).
4. Have the backup screen recording ready.

Scenario 1, throttle then drop: say Meena's sentence, point at the TTFA meter, switch to Slow 3G, add "Ramesh anna order-la innoru ten vada add pannunga", then click Drop network 5 s while starting "Appuram, Selvi akka-ku twenty dosa, evening ancha mani-ku". Point at the log: reconnected, replayed buffered audio, resumed with saved handle. Ask "Ramesh anna order enna?"

Scenario 2, talk over it: "Naalaikku ella orders-um sollunga", then interrupt with "Illa illa, Ramesh order mattum podhum". Point at Barge-in stop and the `interrupted -> flush` log line.

Scenario 3, switch and blur: "Kumar-ku naalaikku madhiyam, uh, fif-teen... fifty? chapathi, please make it by one o'clock." It should ask "Fifty-aa, fifteen-aa?". Show the `tool_call draft_order` and `tool_result` lines: ISO time, enum item, integer qty. Bonus: "Ramesh order poyiducha?" and show `already_placed`.

## Tuning

| Env var | Default | What it does |
|---|---|---|
| `GEMINI_LIVE_MODEL` | `gemini-3.8-live` | Live model. `gemini-4-live` is the newer option. |
| `VAD_SILENCE_MS` | `800` | Silence before end of speech. Tamil speakers pause mid-sentence; too low cuts them off. |
| `VAD_START` / `VAD_END` | `HIGH` / `LOW` | Start sensitivity HIGH = easy barge-in; end LOW = don't end her turn early. Lower start for noisy kitchens. |
| `GEMINI_VOICE` | unset | Optional prebuilt voice. |
| `STORE` | `memory` | `firestore` on Cloud Run. |
| `RELAY_FAKE_LIVE` | unset | `1` = rehearse without an API key (scripted conversation, real tools). `FAKE_GOAWAY_S=20` also forces a GoAway every 20 s. |

## Troubleshooting

- **No audio / mic button does nothing:** use Chrome or Edge on `localhost` or HTTPS. Check the browser's mic permission.
- **"WebCodecs not available":** the client falls back to raw PCM (works, but about 13x more upstream data). Use Chrome/Edge for Opus.
- **"Barge-in" fires when nobody interrupted / bot stops mid-sentence:** the mic is hearing the bot through the laptop speakers. Use earphones on stage. Without earphones, start the relay with `VAD_START=LOW` so the bot's own voice doesn't count as an interruption.
- **`HTTP 404` / "Gemini doesn't know this model":** the model name or API version isn't available to your key. The relay now tries `gemini-3.8-live` and `gemini-4-live` on the default API and `v1alpha` automatically; run `python -m scripts.check_live` to see which one works and pin it with `GEMINI_LIVE_MODELS`.
- **Live connection errors in the log:** check `GEMINI_API_KEY`, the model name (`/healthz` shows it), and that your key has Live API access. After 3 failures the client offers the text fallback.
- **Model ID rejected:** Live model names change often. Check the current list at ai.google.dev/gemini-api/docs/models and set `GEMINI_LIVE_MODEL`.
