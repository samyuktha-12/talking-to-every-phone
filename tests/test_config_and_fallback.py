"""The real Live config builds with the SDK's types, and the fallback loop handles tool calls."""
import asyncio

from google.genai import types

from relay.live import build_config
from tools.store import MemoryStore, get_store, set_store


def test_live_config_builds():
    cfg = build_config(None)
    assert cfg.response_modalities == [types.Modality.AUDIO]
    assert {f.name for f in cfg.tools[0].function_declarations} == {"draft_order", "confirm_order", "add_items", "get_orders"}
    assert cfg.session_resumption.handle is None
    assert cfg.context_window_compression.sliding_window is not None
    assert build_config("abc").session_resumption.handle == "abc"
    # serializes the way the SDK will send it
    cfg.model_dump(exclude_none=True)


class FakeModels:
    """First call: model asks to draft the order. Second call: model replies in text."""

    def __init__(self):
        self.calls = 0

    async def generate_content(self, model, contents, config):
        self.calls += 1
        if self.calls == 1:
            part = types.Part(function_call=types.FunctionCall(name="draft_order", args={
                "customer": "Ramesh anna", "items": [{"item": "IDLI", "qty": 50}],
                "when": "naalaikku kaalaila 7 mani"}))
        else:
            assert contents[-1].parts[0].function_response.name == "draft_order"
            part = types.Part(text="Ramesh-ku naalaikku kaalaila 7 mani-ku 50 idli. Correct-aa?")
        return types.GenerateContentResponse(candidates=[types.Candidate(
            content=types.Content(role="model", parts=[part]))])


class FakeClient:
    def __init__(self):
        self.aio = type("A", (), {"models": FakeModels()})()


def test_fallback_turn_and_tap_confirm(monkeypatch):
    set_store(MemoryStore())
    import fallback.text_turn as ft
    monkeypatch.setattr(ft, "_client", FakeClient())
    out = asyncio.run(ft.text_turn("fb1", "Naalaikku kaalaila fifty idli Ramesh anna-ku, seven mani"))
    assert "Correct-aa?" in out["reply"]
    assert out["draft"] and out["tools"][0]["result"]["status"] == "confirm"
    placed = ft.tap_confirm("fb1", out["draft"]["draft_id"])
    assert placed["status"] == "placed"
    assert ft.tap_confirm("fb1", out["draft"]["draft_id"])["status"] == "already_placed"
    assert len(get_store().list_orders()) == 1
