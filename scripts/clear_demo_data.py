"""Delete orders, drafts, idempotency keys and session handles from Firestore (keeps contacts).

    export GOOGLE_CLOUD_PROJECT=your-project-id
    python -m scripts.clear_demo_data

Uses your gcloud login (gcloud auth application-default login).
"""
import os
import sys

from google.cloud import firestore

project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("PROJECT_ID")
if not project:
    sys.exit("set GOOGLE_CLOUD_PROJECT (or PROJECT_ID) first")
db = firestore.Client(project=project)
for name in ("orders", "drafts", "intents", "sessions"):
    n = 0
    for doc in db.collection(name).stream():
        doc.reference.delete()
        n += 1
    print(f"{name}: deleted {n}")
print("Done. The orders board is empty.")
