#!/usr/bin/env bash
# Preview the existing deployment update without changing cloud resources.
set -euo pipefail
exec bash "$(dirname "$0")/update-cloud-run.sh" --dry-run "$@"
