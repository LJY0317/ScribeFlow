#!/usr/bin/env bash
# Update the images and their reviewed Workspace CLI; Cloud Run keeps all other configuration.
set -euo pipefail

: "${GCP_PROJECT:?Set GCP_PROJECT to the existing Cloud project ID}"
dry_run=false
primary_update=false
strict_cutover=false
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry_run=true ;;
    --primary-update) primary_update=true ;;
    --strict-cutover) strict_cutover=true ;;
    *) echo "Usage: $0 [--dry-run] [--primary-update|--strict-cutover]" >&2; exit 2 ;;
  esac
done
if "$primary_update" && "$strict_cutover"; then
  echo "Choose exactly one update mode." >&2; exit 2
fi

IMAGE="${SCRIBEFLOW_IMAGE:-ghcr.io/ljy0317/scribeflow:sha-$(git rev-parse HEAD)}"
service=scribeflow-mcp
# Read the deployed target using the same resource discovery as audit/uninstall.
target="$(python3 "$(dirname "$0")/cloud-run-resources.py" target)"
read -r gateway_region worker_region job gateway_image <<< "$target"

echo "Existing Gateway: $service ($gateway_region)"
echo "Existing Worker: $job ($worker_region)"
echo "Target image: $IMAGE"
if "$dry_run"; then
  echo "Gateway image: $gateway_image"
  worker_image="$(gcloud run jobs describe "$job" --project="$GCP_PROJECT" --region="$worker_region" \
    --format='value(spec.template.spec.template.spec.containers[0].image)')"
  echo "Worker image: $worker_image"
  echo "Dry run: no cloud resources changed."
  exit 0
fi

if "$strict_cutover"; then
  python3 "$(dirname "$0")/cloud-run-resources.py" strict-cutover-gate "$gateway_image" "$IMAGE"
  echo "One-way cutover: avoid new transcription requests until both images are updated."
elif "$primary_update"; then
  python3 "$(dirname "$0")/cloud-run-resources.py" primary-update-gate "$gateway_image" "$IMAGE"
else
  python3 "$(dirname "$0")/cloud-run-resources.py" release-gate
fi
python3 "$(dirname "$0")/cloud-run-resources.py" rollout-check "$gateway_region" "$worker_region" "$job" "$gateway_image"
python3 "$(dirname "$0")/cloud-run-resources.py" pin-gwscli "$gateway_region"
cli_sha256="$(python3 "$(dirname "$0")/cloud-run-resources.py" gwscli-sha256)"
# These are sequential updates. The strict cutover is permitted only
# when the new Worker rejects old requests before inference. Never auto-rollback.
gcloud run jobs update "$job" --image "$IMAGE" \
  --update-env-vars="SCRIBEFLOW_GWSCLI_SHA256=$cli_sha256" \
  --project="$GCP_PROJECT" --region="$worker_region"
if "$strict_cutover"; then
  python3 "$(dirname "$0")/cloud-run-resources.py" require-idle-worker "$worker_region" "$job"
fi
gcloud run services update "$service" --image "$IMAGE" \
  --update-env-vars="SCRIBEFLOW_GWSCLI_SHA256=$cli_sha256" \
  --project="$GCP_PROJECT" --region="$gateway_region"
echo "Image update complete. Other settings and Secret Manager references retained."
