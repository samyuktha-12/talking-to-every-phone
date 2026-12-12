"""Storage for everything that must survive a reconnect.

Two backends with the same interface:
  * MemoryStore: local development and tests (STORE=memory, the default)
  * FirestoreStore: Cloud Run (STORE=firestore)

Firestore holds: Live API resumption handles, order drafts, orders, and
idempotency keys ("intents"). Session affinity on Cloud Run is best effort,
so none of this can live in a single instance's memory in production.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Callable

DEFAULT_CONTACTS = [
    {"id": "c_ramesh", "name": "Ramesh", "aliases": ["Ramesh anna"], "phone": "+91 98xxxxxx01"},
    {"id": "c_selvi", "name": "Selvi", "aliases": ["Selvi akka"], "phone": "+91 98xxxxxx02"},
    {"id": "c_kumar", "name": "Kumar", "aliases": ["Kumar sir"], "phone": "+91 98xxxxxx03"},
    {"id": "c_lakshmi", "name": "Lakshmi", "aliases": ["Lakshmi amma"], "phone": "+91 98xxxxxx04"},
    {"id": "c_ramya", "name": "Ramya", "aliases": [], "phone": "+91 98xxxxxx05"},
]


class Writer:
    """What an idempotent operation is allowed to do inside its transaction."""

    def get_order(self, order_id: str) -> dict | None: ...
    def put_order(self, order: dict) -> None: ...


class MemoryStore:
    def __init__(self):
        self._lock = threading.RLock()
        self.handles: dict[str, str] = {}
        self.drafts: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.intents: dict[str, dict] = {}
        self.contacts: list[dict] = [dict(c) for c in DEFAULT_CONTACTS]
        self.version = 0

    # sessions
    def get_handle(self, session_id: str) -> str | None:
        return self.handles.get(session_id)

    def save_handle(self, session_id: str, handle: str) -> None:
        self.handles[session_id] = handle

    # contacts
    def list_contacts(self) -> list[dict]:
        return list(self.contacts)

    def add_contact(self, contact: dict) -> None:
        with self._lock:
            self.contacts.append(contact)

    # drafts
    def put_draft(self, draft: dict) -> None:
        self.drafts[draft["id"]] = draft

    def get_draft(self, draft_id: str) -> dict | None:
        return self.drafts.get(draft_id)

    # orders
    def list_orders(self) -> list[dict]:
        return sorted(self.orders.values(), key=lambda o: o["ready_at"])

    def get_order(self, order_id: str) -> dict | None:
        return self.orders.get(order_id)

    def put_order(self, order: dict) -> None:
        self.orders[order["id"]] = order
        self.version += 1

    def delete_session_data(self, session_id: str) -> int:
        """Remove one session's orders, drafts and handle (used to clean up test runs)."""
        with self._lock:
            gone = [k for k, o in self.orders.items() if o.get("session_id") == session_id]
            for k in gone:
                del self.orders[k]
            for k in [k for k, d in self.drafts.items() if d.get("session_id") == session_id]:
                del self.drafts[k]
            self.handles.pop(session_id, None)
            self.version += 1
            return len(gone)

    # idempotency
    def run_once(self, key: str, fn: Callable[[Writer], dict]) -> tuple[dict, bool]:
        """Run fn exactly once per key. Returns (result, created_now)."""
        with self._lock:
            if key in self.intents:
                return self.intents[key]["result"], False
            result = fn(self)
            self.intents[key] = {"result": result, "at": time.time()}
            return result, True


class FirestoreStore:
    def __init__(self, project: str | None = None, database: str | None = None):
        from google.cloud import firestore  # imported lazily so local dev needs no GCP

        self._fs = firestore
        self.db = firestore.Client(project=project, database=database or "(default)")
        self.version = 0
        if not list(self.db.collection("contacts").limit(1).stream()):
            for c in DEFAULT_CONTACTS:
                self.db.collection("contacts").document(c["id"]).set(c)

    def get_handle(self, session_id):
        snap = self.db.collection("sessions").document(session_id).get()
        return snap.get("handle") if snap.exists else None

    def save_handle(self, session_id, handle):
        self.db.collection("sessions").document(session_id).set(
            {"handle": handle, "at": self._fs.SERVER_TIMESTAMP}, merge=True)

    def list_contacts(self):
        return [d.to_dict() for d in self.db.collection("contacts").stream()]

    def add_contact(self, contact):
        self.db.collection("contacts").document(contact["id"]).set(contact)

    def put_draft(self, draft):
        self.db.collection("drafts").document(draft["id"]).set(draft)

    def get_draft(self, draft_id):
        snap = self.db.collection("drafts").document(draft_id).get()
        return snap.to_dict() if snap.exists else None

    def list_orders(self):
        return sorted((d.to_dict() for d in self.db.collection("orders").stream()), key=lambda o: o["ready_at"])

    def get_order(self, order_id):
        snap = self.db.collection("orders").document(order_id).get()
        return snap.to_dict() if snap.exists else None

    def put_order(self, order):
        self.db.collection("orders").document(order["id"]).set(order)
        self.version += 1

    def delete_session_data(self, session_id):
        n = 0
        for name in ("orders", "drafts"):
            for doc in self.db.collection(name).where("session_id", "==", session_id).stream():
                doc.reference.delete()
                n += name == "orders"
        self.db.collection("sessions").document(session_id).delete()
        self.version += 1
        return n

    def run_once(self, key, fn):
        fs, db = self._fs, self.db
        ref = db.collection("intents").document(key)

        class TxnWriter(Writer):
            def __init__(self, txn):
                self.txn = txn

            def get_order(self, order_id):
                snap = db.collection("orders").document(order_id).get(transaction=self.txn)
                return snap.to_dict() if snap.exists else None

            def put_order(self, order):
                self.txn.set(db.collection("orders").document(order["id"]), order)

        @fs.transactional
        def _txn(txn):
            snap = ref.get(transaction=txn)
            if snap.exists:                      # replayed after a reconnect
                return snap.get("result"), False  # same answer, no new side effect
            result = fn(TxnWriter(txn))           # the only side effect
            txn.set(ref, {"result": result, "at": fs.SERVER_TIMESTAMP})
            return result, True

        out = _txn(db.transaction())
        if out[1]:
            self.version += 1
        return out


_store = None


def get_store():
    global _store
    if _store is None:
        kind = os.environ.get("STORE", "memory").lower()
        _store = FirestoreStore(os.environ.get("GOOGLE_CLOUD_PROJECT"),
                                os.environ.get("FIRESTORE_DATABASE")) if kind == "firestore" else MemoryStore()
    return _store


def set_store(store) -> None:
    """For tests."""
    global _store
    _store = store
