from datetime import datetime, timedelta

import pytest

from tools.idempotency import intent_key
from tools.normalize import IST, confusable_question, match_contact, resolve_when
from tools.orders import add_items, confirm_order, dispatch, draft_order, get_orders
from tools.store import DEFAULT_CONTACTS, MemoryStore, set_store

NOW = datetime(2026, 12, 12, 11, 0, tzinfo=IST)


@pytest.fixture(autouse=True)
def fresh_store():
    set_store(MemoryStore())


@pytest.mark.parametrize("phrase,expected", [
    ("naalaikku kaalaila 7 mani-ku", "2026-12-13T07:00:00+05:30"),
    ("Seven mani-ku, naalaikku kaalaila", "2026-12-13T07:00:00+05:30"),
    ("tomorrow 1 o'clock madhiyam", "2026-12-13T13:00:00+05:30"),
    ("naalaikku evening ancha mani", "2026-12-13T17:00:00+05:30"),
    ("nalaiku ezhu mani kaalai", "2026-12-13T07:00:00+05:30"),
    ("naalaikku 7:30 am", "2026-12-13T07:30:00+05:30"),
    ("naalaikku 7.30 kaalaila", "2026-12-13T07:30:00+05:30"),
    ("innaikku saayangaalam 5 mani", "2026-12-12T17:00:00+05:30"),
    ("day after tomorrow 8 am", "2026-12-14T08:00:00+05:30"),
])
def test_resolve_when(phrase, expected):
    r = resolve_when(phrase, NOW)
    assert r.ok, r.question
    assert r.when.isoformat() == expected


def test_ambiguous_time_asks():
    r = resolve_when("naalaikku 7 mani", NOW)
    assert not r.ok and "kaalaila-aa, saayangaalam-aa?" in r.question


def test_missing_time_asks():
    assert not resolve_when("naalaikku", NOW).ok


def test_past_time_asks():
    assert not resolve_when("innaikku kaalaila 7 mani", NOW).ok


def test_contacts():
    assert match_contact("Ramesh anna", DEFAULT_CONTACTS).contact["name"] == "Ramesh"
    assert match_contact("rameshku", DEFAULT_CONTACTS).contact["name"] == "Ramesh"
    assert match_contact("Suresh", DEFAULT_CONTACTS).status == "unknown"


def test_confusables():
    assert confusable_question(15) == "Fifty-aa, fifteen-aa?"
    assert confusable_question(50) == "Fifty-aa, fifteen-aa?"
    assert confusable_question(20) is None


def _draft(**kw):
    args = dict(customer="Ramesh anna", items=[{"item": "IDLI", "qty": 50}, {"item": "VADA", "qty": 20}],
                when="naalaikku kaalaila 7 mani", advance_inr=500)
    args.update(kw)
    return draft_order(session_id="s1", **args)


def test_draft_then_confirm_is_idempotent():
    d = _draft()
    assert d["status"] == "confirm" and "Correct-aa?" in d["readback"]
    first = confirm_order("s1", d["draft_id"])
    again = confirm_order("s1", d["draft_id"])
    assert first["status"] == "placed"
    assert again["status"] == "already_placed"
    assert first["order_id"] == again["order_id"]
    # the model re-drafts the same order after a reconnect: still no second order
    d2 = _draft()
    third = confirm_order("s1", d2["draft_id"])
    assert third["status"] == "already_placed"
    assert get_orders("s1")["count"] == 1


def test_unclear_number_asks_narrow_question():
    d = _draft(items=[{"item": "CHAPATHI", "qty": 50}], heard_clearly=False)
    assert d["status"] == "clarify" and d["question"] == "Fifty-aa, fifteen-aa?"


def test_add_items_once_per_intent():
    d = _draft()
    confirm_order("s1", d["draft_id"])
    a1 = add_items("s1", "Ramesh", [{"item": "VADA", "qty": 10}])
    a2 = add_items("s1", "Ramesh", [{"item": "VADA", "qty": 10}])
    assert a1["status"] == "updated" and a1["items"]["VADA"] == 30
    assert a2["status"] == "already_applied" and a2["items"]["VADA"] == 30
    a3 = add_items("s1", "Ramesh", [{"item": "VADA", "qty": 10}], confirm_duplicate=True)
    assert a3["items"]["VADA"] == 40


def test_unknown_item_and_customer():
    assert _draft(items=[{"item": "BIRYANI", "qty": 5}])["status"] == "clarify"
    assert _draft(customer="Suresh")["status"] == "clarify"
    assert _draft(customer="Suresh", new_customer=True)["status"] == "confirm"


def test_dispatch_never_raises():
    assert dispatch("nope", {}, "s1")["status"] == "error"
    assert dispatch("draft_order", {"bogus": 1}, "s1")["status"] == "error"


def test_intent_key_stable():
    assert intent_key("s", {"b": 1, "a": 2}) == intent_key("s", {"a": 2, "b": 1})
    assert intent_key("s", {"a": 1}) != intent_key("t", {"a": 1})
