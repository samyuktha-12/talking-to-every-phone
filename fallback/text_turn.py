"""Fallback ladder, rungs 2 and 3.

Rung 2 (cascaded path): the phone does speech recognition (browser Web Speech
API with lang ta-IN / en-IN, or any Indic ASR), sends text here, Gemini reasons
over text with the same tools, and the phone speaks the reply (speechSynthesis
or an Indic TTS). Slower, but each request is short and independent, so it
survives a bad link much better than a streaming session.

Rung 3 (text + one tap): the parsed order is shown on screen and confirmed with
a single tap, which calls confirm_order directly with no model in the loop.

Rung 4 (queue and call back) lives on the phone: if this endpoint can't be
reached, the client queues the request and retries when it's back online.
"""
from __future__ import annotations

import os

from google.genai import types

from tools.orders import DECLARATIONS, SYSTEM_PROMPT, dispatch

TEXT_MODEL = os.environ.get("GEMINI_TEXT_MODEL", "gemini-flash-latest")
_histories: dict[str, list] = {}
_client = None


def _get_client():
    global _client
    if _client is None:
        from google import genai
        _client = genai.Client()
    return _client


async def text_turn(session_id: str, text: str) -> dict:
    client = _get_client()
    history = _histories.setdefault(session_id, [])
    history.append(types.Content(role="user", parts=[types.Part(text=text)]))
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT + "\nThis is the text fallback; replies are spoken by a basic TTS, keep them short.",
        tools=[types.Tool(function_declarations=[types.FunctionDeclaration(**d) for d in DECLARATIONS])],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    pending_draft = None
    tool_log = []
    for _ in range(4):
        resp = await client.aio.models.generate_content(model=TEXT_MODEL, contents=history, config=config)
        calls = resp.function_calls or []
        if not calls:
            reply = resp.text or ""
            history.append(types.Content(role="model", parts=[types.Part(text=reply)]))
            del history[:-20]
            return {"reply": reply, "draft": pending_draft, "tools": tool_log}
        history.append(resp.candidates[0].content)
        parts = []
        for fc in calls:
            result = dispatch(fc.name, dict(fc.args or {}), session_id)
            tool_log.append({"name": fc.name, "args": dict(fc.args or {}), "result": result})
            if fc.name == "draft_order" and result.get("status") == "confirm":
                pending_draft = {"draft_id": result["draft_id"], "readback": result["readback"]}
            parts.append(types.Part.from_function_response(name=fc.name, response=result))
        history.append(types.Content(role="user", parts=parts))
    return {"reply": "Konjam problem. Thirumba sollunga? (Please say that again.)", "draft": pending_draft,
            "tools": tool_log}


def tap_confirm(session_id: str, draft_id: str) -> dict:
    """Rung 3: one tap, no model in the loop, still idempotent."""
    return dispatch("confirm_order", {"draft_id": draft_id}, session_id)
