"""The tools Gemini can call, and the confirmation policy.

Rule of thumb from the talk: let the model do the understanding, and let
these tools do the normalizing and the deciding.

  draft_order   -> validates, normalizes, and either asks ONE narrow
                   question ("Fifty-aa, fifteen-aa?") or returns a read-back
  confirm_order -> commits the draft exactly once (idempotency key)
  add_items     -> adds to an existing order exactly once per intent
  get_orders    -> reads orders back
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime

from .idempotency import intent_key
from .normalize import IST, confusable_question, match_contact, resolve_when, speak_when
from .store import get_store

MENU = {"IDLI": "idli", "VADA": "vada", "DOSA": "dosa", "POORI": "poori",
        "PONGAL": "pongal", "CHAPATHI": "chapathi", "UPMA": "upma", "PAROTTA": "parotta"}
MAX_QTY = 500


def _now() -> datetime:
    return datetime.now(IST)


def _items_dict(items) -> tuple[dict[str, int], str | None]:
    """[{"item":"IDLI","qty":50}] -> {"IDLI": 50}. Returns (items, problem)."""
    out: dict[str, int] = {}
    for it in items or []:
        sku = str(it.get("item", "")).upper().strip()
        try:
            qty = int(it.get("qty", 0))
        except (TypeError, ValueError):
            return {}, f"Quantity for {sku.lower() or 'item'} puriyala. Ethana? (How many?)"
        if sku not in MENU:
            return {}, f"{sku.title() or 'Athu'} menu-la illa. Menu: {', '.join(MENU.values())}."
        if qty <= 0 or qty > MAX_QTY:
            return {}, f"{MENU[sku]} ethana? (How many {MENU[sku]}?)"
        out[sku] = out.get(sku, 0) + qty
    if not out:
        return {}, "Enna item venum? (Which items?)"
    return out, None


def _items_text(items: dict[str, int]) -> str:
    return ", ".join(f"{q} {MENU[s]}" for s, q in items.items())


def _public(order: dict, now: datetime | None = None) -> dict:
    when = datetime.fromisoformat(order["ready_at"])
    return {"order_id": order["id"], "customer": order["customer"], "items": order["items"],
            "ready_at": order["ready_at"], "advance_inr": order.get("advance_inr", 0),
            "summary": f"{order['customer']}: {_items_text(order['items'])}, {speak_when(when, now)}"}


# ---------------------------------------------------------------- tools
def draft_order(session_id: str, customer: str, items: list, when: str,
                advance_inr: int = 0, heard_clearly: bool = True, new_customer: bool = False,
                now: datetime | None = None) -> dict:
    store = get_store()
    now = now or _now()

    # 1. who
    if new_customer:
        contact = {"id": "c_" + uuid.uuid4().hex[:8], "name": customer.strip().title(), "aliases": []}
        store.add_contact(contact)
    else:
        m = match_contact(customer, store.list_contacts())
        if m.status != "match":
            return {"status": "clarify", "field": "customer", "question": m.question,
                    "candidates": m.candidates,
                    "hint": "If it's a new customer, call draft_order again with new_customer=true."}
        contact = m.contact

    # 2. what
    parsed, problem = _items_dict(items)
    if problem:
        return {"status": "clarify", "field": "items", "question": problem}
    if not heard_clearly:
        for sku, qty in parsed.items():
            q = confusable_question(qty)
            if q:
                return {"status": "clarify", "field": "qty", "item": sku, "question": q,
                        "instruction": "Ask exactly this short question. Do not guess."}

    # 3. when (resolved here, never by the model)
    w = resolve_when(when, now)
    if not w.ok:
        return {"status": "clarify", "field": "when", "question": w.question}

    draft = {
        "id": "d_" + uuid.uuid4().hex[:10],
        "session_id": session_id,
        "customer": contact["name"],
        "customer_id": contact["id"],
        "items": parsed,
        "ready_at": w.when.isoformat(),
        "advance_inr": int(advance_inr or 0),
        "created_at": now.isoformat(),
    }
    store.put_draft(draft)
    readback = (f"{contact['name']}-ku, {speak_when(w.when, now)}-ku: {_items_text(parsed)}."
                + (f" Advance {draft['advance_inr']} rupees vaangiyaachu." if draft["advance_inr"] else "")
                + " Correct-aa?")
    return {"status": "confirm", "draft_id": draft["id"], "readback": readback, "ready_at": draft["ready_at"],
            "customer": contact["name"], "items": parsed,
            "assumptions": w.assumptions,
            "instruction": "Read this back once in the user's style. Call confirm_order only after a clear yes."}


def confirm_order(session_id: str, draft_id: str) -> dict:
    store = get_store()
    draft = store.get_draft(draft_id)
    if not draft:
        return {"status": "error", "message": "Draft not found. Call draft_order again."}
    canon = {k: draft[k] for k in ("customer_id", "items", "ready_at", "advance_inr")}
    key = intent_key(session_id, {"op": "place", **canon})

    def create(writer):
        order = {"id": "o_" + hashlib.sha1(key.encode()).hexdigest()[:8], **canon,
                 "customer": draft["customer"], "status": "placed", "session_id": session_id,
                 "created_at": _now().isoformat()}
        writer.put_order(order)
        return _public(order)

    result, created = store.run_once(key, create)
    return {"status": "placed" if created else "already_placed", **result,
            "note": None if created else "This exact order was already placed. Nothing new was created."}


def add_items(session_id: str, customer: str, items: list, confirm_duplicate: bool = False) -> dict:
    store = get_store()
    m = match_contact(customer, store.list_contacts())
    if m.status != "match":
        return {"status": "clarify", "field": "customer", "question": m.question}
    parsed, problem = _items_dict(items)
    if problem:
        return {"status": "clarify", "field": "items", "question": problem}
    now = _now()
    upcoming = [o for o in store.list_orders()
                if o["customer_id"] == m.contact["id"] and datetime.fromisoformat(o["ready_at"]) > now]
    if not upcoming:
        return {"status": "clarify", "field": "order",
                "question": f"{m.contact['name']}-ku order illaye. Puthu order-aa? (No order yet. New order?)"}
    target = upcoming[0]
    key = intent_key(session_id, {"op": "add", "order": target["id"], "items": parsed})
    if confirm_duplicate:
        key = key + ":" + uuid.uuid4().hex[:6]

    def apply(writer):
        order = writer.get_order(target["id"]) or target
        merged = dict(order["items"])
        for sku, qty in parsed.items():
            merged[sku] = merged.get(sku, 0) + qty
        order = {**order, "items": merged}
        writer.put_order(order)
        return _public(order)

    result, created = store.run_once(key, apply)
    if not created:
        return {"status": "already_applied", **result,
                "question": f"Already added {_items_text(parsed)}. Innoru {_items_text(parsed)} venuma? (Add again?)",
                "hint": "Only if the user clearly says yes, call add_items again with confirm_duplicate=true."}
    return {"status": "updated", **result}


def get_orders(session_id: str, customer: str | None = None, day: str | None = None) -> dict:
    store = get_store()
    now = _now()
    orders = store.list_orders()
    if customer:
        m = match_contact(customer, store.list_contacts())
        if m.status != "match":
            return {"status": "clarify", "field": "customer", "question": m.question}
        orders = [o for o in orders if o["customer_id"] == m.contact["id"]]
    if day:
        d = day.lower()
        offset = 2 if "after" in d or d.startswith("naalan") else 1 if ("tomorrow" in d or d.startswith("naala") or d.startswith("nala")) else 0 if ("today" in d or d.startswith("inn") or d.startswith("ind")) else None
        if offset is not None:
            target = (now.date().toordinal() + offset)
            orders = [o for o in orders if datetime.fromisoformat(o["ready_at"]).date().toordinal() == target]
    orders = [o for o in orders if datetime.fromisoformat(o["ready_at"]) > now]
    return {"status": "ok", "count": len(orders), "orders": [_public(o, now) for o in orders]}


# ---------------------------------------------------------------- schema
ITEM_SCHEMA = {
    "type": "array",
    "items": {"type": "object", "properties": {
        "item": {"type": "string", "enum": list(MENU)},
        "qty": {"type": "integer", "minimum": 1}}, "required": ["item", "qty"]},
}

DECLARATIONS = [
    {
        "name": "draft_order",
        "description": (
            "Prepare a new order from what the user said. Does NOT place it. Returns either "
            "status=clarify with ONE short question to ask, or status=confirm with a readback to say. "
            "Pass `when` verbatim, exactly as the user said it, e.g. 'naalaikku kaalaila 7 mani', "
            "'tomorrow 1 o clock madhiyam', 'evening ancha mani'. Never convert times or dates yourself. "
            "Pass the customer as said, e.g. 'Ramesh anna'. Quantities as integers: 'fifty idli' -> IDLI 50. "
            "Set heard_clearly=false if you are at all unsure about any number (fifteen vs fifty)."),
        "parameters_json_schema": {
            "type": "object",
            "properties": {
                "customer": {"type": "string"},
                "items": ITEM_SCHEMA,
                "when": {"type": "string", "description": "Time phrase verbatim, Tamil/English mix allowed."},
                "advance_inr": {"type": "integer", "minimum": 0},
                "heard_clearly": {"type": "boolean"},
                "new_customer": {"type": "boolean"},
            },
            "required": ["customer", "items", "when"],
        },
    },
    {
        "name": "confirm_order",
        "description": "Place a drafted order after the user clearly says yes (seri, aama, ok, yes). Safe to retry.",
        "parameters_json_schema": {"type": "object", "properties": {"draft_id": {"type": "string"}},
                                   "required": ["draft_id"]},
    },
    {
        "name": "add_items",
        "description": "Add items to a customer's next upcoming order, e.g. 'Ramesh order-la innoru 10 vada'.",
        "parameters_json_schema": {
            "type": "object",
            "properties": {"customer": {"type": "string"}, "items": ITEM_SCHEMA,
                           "confirm_duplicate": {"type": "boolean"}},
            "required": ["customer", "items"],
        },
    },
    {
        "name": "get_orders",
        "description": "Read upcoming orders. Optional customer as said, optional day ('today', 'naalaikku').",
        "parameters_json_schema": {
            "type": "object",
            "properties": {"customer": {"type": "string"}, "day": {"type": "string"}},
        },
    },
]

_FUNCS = {"draft_order": draft_order, "confirm_order": confirm_order,
          "add_items": add_items, "get_orders": get_orders}


def dispatch(name: str, args: dict, session_id: str) -> dict:
    """Run a tool by name. Never raises: errors go back to the model as data."""
    fn = _FUNCS.get(name)
    if not fn:
        return {"status": "error", "message": f"Unknown tool {name}"}
    allowed = set(fn.__code__.co_varnames[: fn.__code__.co_argcount]) - {"session_id", "now"}
    clean = {k: v for k, v in (args or {}).items() if k in allowed}
    try:
        return fn(session_id=session_id, **clean)
    except TypeError as e:
        return {"status": "error", "message": f"Bad arguments: {e}"}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "message": f"{type(e).__name__}: {e}"}


SYSTEM_PROMPT = """You are the order assistant for Meena's tiffin centre in Pollachi, Tamil Nadu.
You talk to Meena on her phone. She speaks Tamil and English mixed together (Tanglish).

How to talk:
- Reply in the same mix she uses. Short, warm, practical. One or two sentences.
- Numbers can be in English. Never lecture, never explain the technology.
- If she interrupts you, stop and answer her new question.

How to work:
- New order: call draft_order. Pass the customer and the time phrase exactly as she said them.
  Never convert dates or times yourself; the tool does that.
- If draft_order returns status=clarify, ask exactly its question, nothing more, then call draft_order again.
- If it returns status=confirm, read back the readback once, naturally. Only after a clear yes
  (seri, aama, ok, correct, yes) call confirm_order with the draft_id.
- If you are not fully sure about a number (fifteen vs fifty, thirteen vs thirty), set heard_clearly=false.
- Adding to an existing order: call add_items. Reading orders: call get_orders.
- If a tool says already_placed or already_applied, tell her it is already done. Do not place it again.
- Never invent orders, prices or customers.
"""
