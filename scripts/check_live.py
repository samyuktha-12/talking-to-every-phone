"""Check that your key can open a Gemini Live session, before you go on stage.

    export GEMINI_API_KEY=...
    python -m scripts.check_live

For each model in GEMINI_LIVE_MODELS (default: gemini-3.8-live, gemini-4-live), on the
default API version and then v1alpha, it
opens a Live session, says hello, and waits for audio back. It prints exactly what
failed, and which model to use.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

from google.genai import types


async def try_model(client, model: str) -> tuple[bool, str]:
    cfg = types.LiveConnectConfig(response_modalities=[types.Modality.AUDIO],
                                  output_audio_transcription=types.AudioTranscriptionConfig())
    t0 = time.time()
    try:
        async with client.aio.live.connect(model=model, config=cfg) as s:
            t_open = time.time() - t0
            await s.send_realtime_input(text="Say vanakkam in one word.")
            audio, text = 0, ""
            async def read():
                nonlocal audio, text
                async for msg in s.receive():
                    if msg.data:
                        audio += len(msg.data)
                    sc = msg.server_content
                    if sc and sc.output_transcription and sc.output_transcription.text:
                        text += sc.output_transcription.text
            await asyncio.wait_for(read(), 20)
            if audio:
                return True, f"connected in {t_open:.1f}s, got {audio / 48000:.1f}s of audio back: {text.strip()!r}"
            return False, f"connected in {t_open:.1f}s but no audio came back"
    except Exception as e:  # noqa: BLE001
        from relay.live import explain_error
        reason, _ = explain_error(e)
        return False, f"{reason}\n      raw: {type(e).__name__}: {str(e)[:300]}"


async def main() -> int:
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        print("GEMINI_API_KEY is not set in this terminal.\n  export GEMINI_API_KEY=AIza...   (from aistudio.google.com/apikey)")
        return 1
    from google import genai

    from relay.live import LIVE_CANDIDATES
    ok_models = []
    for m, v in LIVE_CANDIDATES:
        client = genai.Client() if v == "default" else genai.Client(http_options={"api_version": v})
        print(f"• {m}  [api {v}] ...", flush=True)
        ok, msg = await try_model(client, m)
        print(("  OK    " if ok else "  FAIL  ") + msg)
        if ok:
            ok_models.append((m, v))
            break
    print()
    if ok_models:
        m, v = ok_models[0]
        print(f"Works: {m} on API {v}. The relay will find it automatically; to pin it:")
        print(f"  export GEMINI_LIVE_MODELS={m}" + ("" if v == "default" else f"  GEMINI_API_VERSIONS={v}"))
        return 0
    print("No Live model worked with this key. Fix the first error above, then run this again.")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
