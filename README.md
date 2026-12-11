<h1 align="center">Talking to Every Phone</h1>

<p align="center">
  <b>A real-time, multilingual voice agent that works on a ₹10,000 phone over patchy 4G.</b><br>
  Built on the Gemini Live API and Cloud Run.
</p>

<p align="center">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="Gemini Live API" src="https://img.shields.io/badge/Gemini-Live%20API-4285F4?logo=googlegemini&logoColor=white">
  <img alt="Cloud Run" src="https://img.shields.io/badge/Google%20Cloud-Run-34A853?logo=googlecloud&logoColor=white">
  <img alt="Firestore" src="https://img.shields.io/badge/Firestore-state-EA4335?logo=firebase&logoColor=white">
  <img alt="Opus over WebCodecs" src="https://img.shields.io/badge/audio-Opus%20%C2%B7%20WebCodecs-F9AB00">
</p>

<p align="center">
  <img src="docs/images/demo.gif" alt="Demo: a Tanglish order is drafted, clarified, confirmed and protected from duplicates" width="900">
</p>

<p align="center">
  From the talk <i>"Talking to Every Phone: Voice AI for Multilingual, Low-Bandwidth Users with Gemini"</i> · DevFest Coimbatore 2026
</p>

<p align="center">
  <a href="#run-it-locally">Run it</a> ·
  <a href="#see-it-in-action">Screenshots</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#where-each-idea-lives">Code map</a> ·
  <a href="#tests-and-evals">Tests</a> ·
  <a href="#deploy-to-cloud-run">Deploy</a>
</p>

---

## The problem

Meena runs a tiffin centre in Pollachi. Every evening she takes orders like this, spoken, in Tamil and English mixed together:

> *"Naalaikku kaalaila fifty idli, twenty vada. Ramesh anna order. Seven mani-ku ready pannanum. Advance five hundred vaangiyaachu."*
>
> Tomorrow morning, 50 idlis and 20 vadas for Ramesh, ready by 7. ₹500 advance received.

Most voice apps assume typed English, fast networks and flagship phones. Meena has code-mixed speech, a 4G connection that crawls in the kitchen, and an entry-level Android. This repo is a working reference for building voice AI that holds up under those conditions.

## What it does

- **Talk naturally in Tanglish.** Gemini Live hears the audio directly, including hesitation and tone.
- **Uses about 13× less data.** Phones send Opus (~20 kbps) instead of raw PCM (256 kbps); conversion to PCM happens inside Google's network.
- **Survives dropped connections.** The phone keeps recording while offline; the session resumes with a saved handle and replays what was said.
- **Stops instantly when interrupted.** On barge-in, queued audio is flushed on the phone, so the bot never talks over the user.
- **Asks instead of guessing.** "Fifty-aa, fifteen-aa?" for unclear numbers, "kaalaila-aa, saayangaalam-aa?" for unclear times.
- **Never places an order twice.** Tool calls are idempotent, so a retry after a reconnect can't duplicate an order.
- **Degrades gracefully.** If live voice keeps failing, it steps down to text plus one-tap confirm, then to an offline queue.

## See it in action

<table>
  <tr>
    <td width="50%"><img src="docs/images/normalized.png" alt="Order normalized by the tool"><br><b>Tanglish in, timestamp out.</b> Gemini passes <i>"naalaikku kaalaila seven mani"</i> as said; the tool turns it into <code>ready_at</code> and reads it back before placing.</td>
    <td width="50%"><img src="docs/images/order-placed.png" alt="Order placed"><br><b>Placed after a clear yes.</b> "Seri" confirms the order. It's saved once and appears on the board.</td>
  </tr>
  <tr>
    <td><img src="docs/images/clarify.png" alt="Asks Fifty-aa, fifteen-aa?"><br><b>Asks instead of guessing.</b> An unclear quantity gets one narrow question, "Fifty-aa, fifteen-aa?", not "please repeat".</td>
    <td><img src="docs/images/duplicate-blocked.png" alt="Duplicate blocked"><br><b>No second order.</b> "Did it go through?" makes the model retry; the idempotency key returns the stored result instead.</td>
  </tr>
  <tr>
    <td><img src="docs/images/network-dropped.png" alt="Network dropped"><br><b>Network drops, nothing is lost.</b> The phone keeps recording and shows how much audio it's holding.</td>
    <td><img src="docs/images/resumed.png" alt="Resumed with saved handle"><br><b>Same conversation, resumed.</b> The relay reconnects with the saved resumption handle and replays what she said offline.</td>
  </tr>
  <tr>
    <td><img src="docs/images/fallback.png" alt="Fallback to text and one tap"><br><b>A fallback ladder, not an error screen.</b> If live voice keeps failing, it steps down to speech recognition on the phone, Gemini over text and a one-tap confirm.</td>
    <td align="center"><img src="docs/images/phone.png" alt="Full-screen on a real phone" width="260"><br><b>On a real phone</b> the presenter frame disappears and the app is the whole screen.</td>
  </tr>
</table>

The dashboard beside the phone shows what usually stays invisible: **time to first audio**, **barge-in stop time**, **uplink kbps** (Opus vs raw PCM) and **seconds buffered offline**, plus a spotlight on each key moment.

## Architecture

```mermaid
flowchart LR
    PHONE["📱 <b>Phone</b> · browser<br/>Mic → Opus encoder<br/>Jitter buffer · flush on barge-in<br/>Buffers audio while offline"]
    RELAY["☁️ <b>Cloud Run relay</b><br/>Opus ↔ PCM<br/>Live loop: interrupted · resumption ·<br/>tool_call · go_away<br/>Tools run server-side"]
    GEMINI["✨ <b>Gemini Live API</b><br/>Native audio model<br/>VAD · barge-in · function calling"]
    FS[("🔥 <b>Firestore</b><br/>resume handles · drafts<br/>orders · idempotency keys")]

    PHONE <== "Opus · ~20 kbps<br/>the slow link" ==> RELAY
    RELAY <-- "PCM 16 kHz in · 24 kHz out<br/>inside Google's network" --> GEMINI
    RELAY <--> FS

    classDef phone fill:#E8F0FE,stroke:#4285F4,stroke-width:2px,color:#1F1F1F
    classDef relay fill:#E6F4EA,stroke:#34A853,stroke-width:2px,color:#1F1F1F
    classDef gem fill:#FEF7E0,stroke:#F9AB00,stroke-width:2px,color:#1F1F1F
    classDef store fill:#FCE8E6,stroke:#EA4335,stroke-width:2px,color:#1F1F1F
    class PHONE phone
    class RELAY relay
    class GEMINI gem
    class FS store
```

The slow link (phone ↔ relay) only ever carries Opus. Raw PCM, tool execution and state all stay inside Google Cloud.

### One order, end to end

```mermaid
sequenceDiagram
    autonumber
    actor M as Meena
    participant P as Phone
    participant R as Cloud Run relay
    participant G as Gemini Live
    participant T as Tools + Firestore

    M->>P: "Naalaikku kaalaila fifty idli, twenty vada,<br/>Ramesh anna, seven mani-ku"
    P->>R: Opus frames (~20 kbps)
    R->>G: PCM 16 kHz
    G->>R: tool_call draft_order(customer "Ramesh anna",<br/>when "naalaikku kaalaila seven mani")
    R->>T: normalize on the server
    T-->>R: confirm · ready_at 2026-12-13T07:00+05:30
    R->>G: tool response
    G-->>P: "Ramesh-ku naalaikku 7 mani-ku: 50 idli, 20 vada. Correct-aa?" (audio, via relay)
    M->>P: "Seri"
    P->>G: "Seri" (via relay)
    G->>R: tool_call confirm_order
    R->>T: run once per intent key
    T-->>R: placed
    G-->>P: "Done! Order note pannitten." (audio, via relay)

    Note over P,R: Network drops: phone keeps recording,<br/>reconnects, replays the buffer
    Note over R,G: GoAway or drop: reconnect with the saved resumption handle
    Note over R,T: Retry after reconnect: same intent, same key → no second order
```

## Run it locally

Needs **Python 3.11+** and **Chrome or Edge** (for WebCodecs Opus). Get a Gemini API key at [aistudio.google.com/apikey](https://aistudio.google.com/apikey).

```bash
git clone https://github.com/samyuktha-12/talking-to-every-phone.git
cd talking-to-every-phone
python3 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt

export GEMINI_API_KEY="your-key"                         # Windows: $env:GEMINI_API_KEY="your-key"
python -m scripts.check_live                             # checks your key and finds a working Live model
uvicorn relay.main:app --port 8080
```

Open **http://localhost:8080**, tap the mic, and try:

- *"Naalaikku kaalaila fifty idli, twenty vada, Ramesh anna order, seven mani-ku ready pannanum."* Then *"Seri."*
- Interrupt it while it's speaking.
- Click **Drop network** while you're talking, and watch it resume.
- Switch **Codec** to Raw PCM and compare the uplink kbps.

**No API key?** Run `RELAY_FAKE_LIVE=1 uvicorn relay.main:app --port 8080`. A scripted conversation runs through the real tools, with a tone instead of a voice, so you can explore the UI, Opus, reconnects and barge-in offline.

## Where each idea lives

| Idea | Code |
|---|---|
| Relay loop: the four Live API messages that matter (`interrupted`, `session_resumption_update`, `tool_call`, `go_away`) | [`relay/live.py`](relay/live.py) |
| Opus ↔ PCM, so the slow link carries ~20 kbps instead of 256 | [`relay/opus.py`](relay/opus.py), encoder in [`client/app.js`](client/app.js) |
| Time-to-first-audio and barge-in meters | [`client/ttfa.js`](client/ttfa.js) |
| Buffering while offline, flush on interrupt, echo guard | [`client/app.js`](client/app.js) |
| Tanglish normalization: *"naalaikku kaalaila 7 mani"* → `2026-12-13T07:00+05:30` | [`tools/normalize.py`](tools/normalize.py) |
| Confirm by the cost of being wrong (clarify vs read back) | [`tools/orders.py`](tools/orders.py) `draft_order` |
| Idempotent tool calls: same intent, same key | [`tools/idempotency.py`](tools/idempotency.py), [`tools/store.py`](tools/store.py) `run_once` |
| Fallback ladder: text + one tap, offline queue | [`fallback/text_turn.py`](fallback/text_turn.py), [`client/app.js`](client/app.js) |
| Evals scored on tool calls, not transcripts | [`evals/`](evals) |

### Design choices worth stealing

1. **Normalize in tools, not prompts.** The model passes what the user *said* (`"naalaikku kaalaila 7 mani"`); the server turns it into a timestamp. Items are enums and money is an integer. Prompts drift; schemas don't.
2. **Confirm by cost, not confidence.** Low cost and clear: just do it. High cost and clear: read back once. Unclear: ask one narrow question.
3. **Key side effects by intent.** `sha256(session + canonical order)` inside a Firestore transaction means a retried tool call returns the stored result instead of creating a second order.
4. **Reconnecting is the normal path.** A Live connection lasts about 10 minutes, Cloud Run caps WebSockets at the request timeout, and real networks drop. Save every resumption handle; buffer audio on the phone.
5. **Measure what users feel.** Time-to-first-audio at P50 and P95, per network type. Not tokens per second.

## Tests and evals

```bash
pytest -q                          # unit + integration tests, no API key needed
pytest -m live -v -s               # against the real Gemini Live API (needs GEMINI_API_KEY)
python -m evals.run_evals          # Tanglish cases through the tool layer, offline
python -m evals.run_evals --model  # the same cases through Gemini
python -m evals.bench ttfa-*.jsonl # P50/P95 time-to-first-audio from the client's "Export metrics"
```

The live tests check that the session opens with the relay's config, that Meena's order becomes the right `draft_order`, that nothing is placed before the user says yes, that ambiguous times and quantities are clarified, that "did it go through?" never duplicates an order, and that resumption works.

To add your own language or dialect, add cases to [`evals/tanglish/cases.jsonl`](evals/tanglish/cases.jsonl). Recordings from real speakers beat synthetic voices: save them as `evals/tanglish/audio/<case-id>.wav`.

## Deploy to Cloud Run

```bash
export PROJECT_ID=your-gcp-project
./deploy.sh
```

This deploys to `asia-south1` with Firestore for state, the API key in Secret Manager, `--timeout=3600` (WebSockets live as long as the request timeout) and `--session-affinity`. It also sets `--min-instances=1` to avoid cold starts; set it back to 0 when you're not using it, to save cost.

## Configuration

| Variable | Default | What it does |
|---|---|---|
| `GEMINI_API_KEY` | none | Your Gemini API key |
| `GEMINI_LIVE_MODELS` | `gemini-3.8-live,gemini-4-live` | Live models to try, in order |
| `GEMINI_API_VERSIONS` | `v1alpha,default` | API versions to try, in order |
| `GEMINI_TEXT_MODEL` | `gemini-flash-latest` | Model for the text fallback and `--model` evals |
| `STORE` | `memory` | `firestore` on Cloud Run |
| `VAD_SILENCE_MS` | `800` | Silence before end of speech. Tamil speakers pause mid-sentence; too low cuts them off. |
| `VAD_START` / `VAD_END` | `HIGH` / `LOW` | Start sensitivity (barge-in ease) and end sensitivity (patience) |
| `TRANSCRIBE_LANGS` | `ta-IN,en-IN` | Language hints for transcription |
| `RELAY_FAKE_LIVE` | unset | `1` runs without an API key, using a scripted conversation |

## Troubleshooting

- **`HTTP 404` / "model not available":** model names and API versions change. Run `python -m scripts.check_live` to see which combination works with your key, then set `GEMINI_LIVE_MODELS` and `GEMINI_API_VERSIONS`.
- **"API key rejected":** check the key at aistudio.google.com/apikey, and that it's exported in the same terminal that runs the relay.
- **Mic doesn't start:** use Chrome or Edge, on `localhost` or HTTPS, and allow microphone access.
- **The bot keeps getting interrupted by itself:** the mic is hearing the speakers. Use earphones, keep **Echo guard** on, or start with `VAD_START=LOW`.
- **"WebCodecs not available":** the client falls back to raw PCM, which works but uses much more bandwidth.

## Adapting it

The orders, menu and contacts are just an example domain. To build your own agent, swap the tools in [`tools/orders.py`](tools/orders.py), keep the patterns (normalize in tools, confirm by cost, idempotent side effects), and update the eval cases. The relay, client and fallback don't need to change.

---

Built by **Samyuktha M S** · [@samyuktha-12](https://github.com/samyuktha-12) · DevFest Coimbatore 2026, GDG Coimbatore. Issues and pull requests welcome, especially new eval cases in other Indian languages.
