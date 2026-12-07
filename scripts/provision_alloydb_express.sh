#!/usr/bin/env bash
set -euo pipefail

# ============================================================================
# Provision Google Cloud AlloyDB Express ($0 Monthly Free Tier: 50 CUs + 2 GB)
# Supported Express regions: europe-west2, us-west1, asia-east1, asia-east2,
#                            asia-northeast1, asia-southeast1, australia-southeast1
# ============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

PROJECT_ID="${GCP_PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GCP_REGION:-europe-west2}"
CLUSTER_ID="${CLUSTER_ID:-payguard-express}"
INSTANCE_ID="${INSTANCE_ID:-payguard-express-primary}"

if [[ -z "${PROJECT_ID}" ]]; then
  echo "ERROR: Set GCP_PROJECT_ID (or run 'gcloud config set project YOUR_PROJECT_ID')." >&2
  exit 1
fi

cd "${REPO_ROOT}"
exec uv run python scripts/manage_alloydb_express.py up \
  --project "${PROJECT_ID}" \
  --region "${REGION}" \
  --cluster "${CLUSTER_ID}" \
  --instance "${INSTANCE_ID}" \
  "$@"

