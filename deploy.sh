#!/usr/bin/env bash
# Deploy the relay + client to Cloud Run, close to Coimbatore (Mumbai region).
# Prereqs: gcloud installed and logged in, a project with billing, and a Gemini API key.
#   export PROJECT_ID=your-project
#   ./deploy.sh
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?set PROJECT_ID}"
REGION="${REGION:-asia-south1}"
SERVICE="${SERVICE:-talking-to-every-phone}"
MODEL="${GEMINI_LIVE_MODEL:-gemini-3.8-live}"

gcloud config set project "$PROJECT_ID"
gcloud services enable run.googleapis.com firestore.googleapis.com secretmanager.googleapis.com cloudbuild.googleapis.com

# Firestore holds resumption handles, drafts, orders and idempotency keys.
gcloud firestore databases describe --database="(default)" >/dev/null 2>&1 || \
  gcloud firestore databases create --location="$REGION" --type=firestore-native

# Gemini API key in Secret Manager (paste it when prompted the first time).
if ! gcloud secrets describe gemini-api-key >/dev/null 2>&1; then
  read -rsp "Gemini API key: " KEY; echo
  printf '%s' "$KEY" | gcloud secrets create gemini-api-key --data-file=-
fi
SA="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')-compute@developer.gserviceaccount.com"
gcloud secrets add-iam-policy-binding gemini-api-key --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor >/dev/null
gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$SA" --role=roles/datastore.user >/dev/null

# --timeout=3600: WebSockets are cut at the request timeout (default 5 min, max 60).
# --session-affinity: best effort only, which is why state lives in Firestore.
# --min-instances=1: no cold start on the first request. Set it back to 0 when idle to save cost.
gcloud run deploy "$SERVICE" \
  --source . \
  --region "$REGION" \
  --allow-unauthenticated \
  --timeout=3600 \
  --session-affinity \
  --min-instances=1 \
  --concurrency=40 \
  --cpu=1 --memory=1Gi \
  --set-env-vars "STORE=firestore,GOOGLE_CLOUD_PROJECT=$PROJECT_ID,GEMINI_LIVE_MODEL=$MODEL,GEMINI_LIVE_MODELS=$MODEL,GEMINI_API_VERSIONS=${GEMINI_API_VERSIONS:-v1alpha}" \
  --set-secrets "GEMINI_API_KEY=gemini-api-key:latest"

echo
echo "Done. Open: $(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
echo "To save cost when idle: gcloud run services update $SERVICE --region $REGION --min-instances=0"
