"""Idempotency keys: a retry must never cook 100 idlis.

Every side-effecting tool call is keyed by its *intent*, not by the call.
The same order in the same session always produces the same key, no matter
how many times the model calls the tool after a reconnect.

The transactional "run once" lives in store.py (Firestore transaction in
production, a lock in local development).
"""
from __future__ import annotations

import hashlib
import json


def intent_key(session_id: str, order: dict) -> str:   # same intent, same key
    canon = json.dumps(order, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{session_id}|{canon}".encode()).hexdigest()
