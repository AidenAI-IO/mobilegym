#!/usr/bin/env bash
# Promote only a release already verified on the SHA-pinned host.
set -euo pipefail
: "${IMAGE_PREFIX:?}" "${GITHUB_SHA:?}"

previous_digest() {
  local output digest
  if ! output=$(docker buildx imagetools inspect "$1:latest" 2>&1); then
    # A new package has no prior tag. Never mistake auth or network errors for it.
    if [[ "$output" == *"$1:latest: not found"* || "$output" == *"manifest unknown"* ]]; then
      return 0
    fi
    echo "$output" >&2
    return 1
  fi
  digest=$(awk '$1 == "Digest:" {print $2; exit}' <<< "$output")
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "Invalid digest for $1:latest" >&2; return 1; }
  echo "$digest"
}

web=$(previous_digest "$IMAGE_PREFIX-web")
api=$(previous_digest "$IMAGE_PREFIX-api")

promote() {
  docker buildx imagetools create --tag "$IMAGE_PREFIX-$1:latest" "$IMAGE_PREFIX-$1$2"
}

recover() {
  local status=$?
  trap - EXIT
  if [[ -n "$web" && -n "$api" ]]; then
    echo "::warning::Promotion failed. Restoring both previous image digests."
    promote web "@$web" || echo "::error::Failed to restore web:latest"
    promote api "@$api" || echo "::error::Failed to restore api:latest"
  else
    # GHCR cannot remove a single tag without risking the matching SHA tag.
    echo "::warning::No previous pair. Retrying both verified images."
    promote web ":$GITHUB_SHA" || echo "::error::Failed to recover web:latest"
    promote api ":$GITHUB_SHA" || echo "::error::Failed to recover api:latest"
  fi
  exit "$status"
}

trap recover EXIT
promote web ":$GITHUB_SHA"
promote api ":$GITHUB_SHA"
trap - EXIT
