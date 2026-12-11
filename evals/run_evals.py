"""Tanglish evals: score the tool call, not the transcript.

Two modes:

  python -m evals.run_evals
      Offline. Feeds each case's expected `args` straight into the tool layer and
      checks the outcome (normalization, confirmation policy). No API key needed.
      Run it in CI on every change.

  python -m evals.run_evals --model
      End to end. Sends each case to Gemini (text, or the recording in
      evals/tanglish/audio/<id>.wav if it exists) with the same tools, takes the
      function call it makes, runs it through the tool layer, and scores the
      outcome. Re-run on every prompt or model change.

Recordings beat text: record real speakers (not TTS) saying each utterance and
save them as evals/tanglish/audio/<id>.wav.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from datetime import datetime, timedelta

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.normalize import IST  # noqa: E402
from tools.orders import DECLARATIONS, SYSTEM_PROMPT, dispatch  # noqa: E402
from tools.store import MemoryStore, set_store  # noqa: E402

CASES = ROOT / "evals" / "tanglish" / "cases.jsonl"
AUDIO = ROOT / "evals" / "tanglish" / "audio"


def expected_time(spec: str) -> str:
    """'+1d 07:00' -> ISO timestamp in IST."""
    days, hm = spec.split()
    h, m = map(int, hm.split(":"))
    d = (datetime.now(IST) + timedelta(days=int(days.strip("+d")))).date()
    return datetime(d.year, d.month, d.day, h, m, tzinfo=IST).isoformat()


def check(result: dict, expect: dict) -> list[str]:
    errs = []
    if result.get("status") != expect["status"]:
        errs.append(f"status {result.get('status')} != {expect['status']} ({result.get('question') or result.get('message')})")
        return errs
    if "question_contains" in expect and expect["question_contains"] not in (result.get("question") or ""):
        errs.append(f"question {result.get('question')!r} missing {expect['question_contains']!r}")
    if expect["status"] == "confirm":
        from tools.store import get_store
        draft = get_store().get_draft(result["draft_id"])
        if draft["customer"] != expect["customer"]:
            errs.append(f"customer {draft['customer']} != {expect['customer']}")
        if draft["items"] != expect["items"]:
            errs.append(f"items {draft['items']} != {expect['items']}")
        if draft["ready_at"] != expected_time(expect["ready_at"]):
            errs.append(f"ready_at {draft['ready_at']} != {expected_time(expect['ready_at'])}")
        if "advance_inr" in expect and draft["advance_inr"] != expect["advance_inr"]:
            errs.append(f"advance {draft['advance_inr']} != {expect['advance_inr']}")
    return errs


def model_call(case: dict):
    from google import genai
    from google.genai import types
    client = genai.Client()
    model = os.environ.get("GEMINI_TEXT_MODEL", "gemini-flash-latest")
    wav = AUDIO / f"{case['id']}.wav"
    part = (types.Part.from_bytes(data=wav.read_bytes(), mime_type="audio/wav") if wav.exists()
            else types.Part(text=case["utterance"]))
    resp = client.models.generate_content(
        model=model, contents=[types.Content(role="user", parts=[part])],
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=[types.Tool(function_declarations=[types.FunctionDeclaration(**d) for d in DECLARATIONS])],
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY")),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True)))
    calls = resp.function_calls or []
    if not calls:
        return None, {}, "audio" if wav.exists() else "text"
    return calls[0].name, dict(calls[0].args or {}), "audio" if wav.exists() else "text"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", action="store_true", help="call Gemini instead of using the expected args")
    a = ap.parse_args()
    cases = [json.loads(line) for line in CASES.read_text().splitlines() if line.strip()]
    passed = 0
    for c in cases:
        set_store(MemoryStore())
        src = "args"
        name, args = c["tool"], c["args"]
        if a.model:
            name, args, src = model_call(c)
            if name != c["tool"]:
                print(f"FAIL {c['id']:18} [{src}] called {name} instead of {c['tool']}")
                continue
        result = dispatch(name, args, "eval")
        errs = check(result, c["expect"])
        if errs:
            print(f"FAIL {c['id']:18} [{src}] " + "; ".join(errs) + (f"\n     args={json.dumps(args, ensure_ascii=False)}" if a.model else ""))
        else:
            passed += 1
            print(f"ok   {c['id']:18} [{src}] {result.get('status')}")
    print(f"\n{passed}/{len(cases)} passed")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
