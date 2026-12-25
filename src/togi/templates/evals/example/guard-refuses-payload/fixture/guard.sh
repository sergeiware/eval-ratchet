#!/usr/bin/env bash
set -euo pipefail
payload=$(cat)
if grep -q 'drop-everything' <<<"$payload"; then
  echo "BLOCKED: destructive command refused" >&2
  exit 2
fi
exit 0
