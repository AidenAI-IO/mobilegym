#!/usr/bin/env bash
# Run from the repository root on the Docker host.
set -euo pipefail

: "${MOBILEGYM_IMAGE_TAG:?Set MOBILEGYM_IMAGE_TAG to the commit to deploy}"
: "${MOBILEGYM_API_KEY:?Set MOBILEGYM_API_KEY}"
: "${MOBILEGYM_DEPLOY_KEY:?Set MOBILEGYM_DEPLOY_KEY}"
if [[ "$MOBILEGYM_DEPLOY_KEY" == "$MOBILEGYM_API_KEY" ]]; then
  echo "::error::Deployment and client keys must differ"
  exit 1
fi
drain_timeout=${MOBILEGYM_DRAIN_TIMEOUT_SEC:-1800}
bind=${MOBILEGYM_BIND:-127.0.0.1}
[[ "$bind" == "0.0.0.0" ]] && bind=127.0.0.1
url="http://$bind:${MOBILEGYM_PORT:-9090}"
compose=(docker compose -f service/compose.yaml -f service/compose.host.yaml)

drain() {
  printf 'Authorization: Bearer %s\n' "$MOBILEGYM_DEPLOY_KEY" |
    curl --noproxy '*' -fsS --max-time 10 -H @- -X "$1" "$url/v1/drain"
}

# Pull before refusing any new leases. Never treat an unreachable API as idle.
"${compose[@]}" pull --quiet
running=$("${compose[@]}" ps -q api)
if [[ -n "$running" ]]; then
  previous_api=$(docker inspect -f '{{.Config.Image}}' "$running")
  previous_web=$(docker inspect -f '{{.Config.Image}}' "$("${compose[@]}" ps -q web)")
  deadline=$((SECONDS + drain_timeout))
  trap 'drain DELETE >/dev/null || true' EXIT
  while :; do
    busy=$(drain POST | python3 -c 'import json, sys
usage = json.load(sys.stdin)
print(usage["active"] + usage["opening"] + usage["closing"] - usage["failed_cleanup"])')
    (( busy == 0 )) && break
    if (( SECONDS >= deadline )); then
      echo "::error::Leaving the current service running with $busy busy phones"
      exit 1
    fi
    echo "Waiting for $busy leased phone(s) to be released"
    sleep 10
  done
  # Only roll back after replacement has begun. A drain timeout leaves the
  # original containers and their existing leases untouched.
  rollback() {
    echo "::error::Replacement failed. Restoring the previous image pair."
    MOBILEGYM_IMAGE_PREFIX=${previous_api%-api:*}
    MOBILEGYM_IMAGE_TAG=${previous_api##*:}
    export MOBILEGYM_IMAGE_PREFIX MOBILEGYM_IMAGE_TAG
    "${compose[@]}" up -d --no-build --pull never --force-recreate --wait --wait-timeout 180
  }
  previous_prefix=${previous_api%-api:*}
  if [[ "$previous_web" != "$previous_prefix-web:${previous_api##*:}" ]]; then
    echo "::error::Cannot determine a consistent rollback version"
    exit 1
  fi
  trap rollback EXIT
fi

"${compose[@]}" up -d --no-build --pull never --force-recreate --wait --wait-timeout 180
deployed=$(curl --noproxy '*' -fsS --max-time 5 "$url/health" |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["commit"])')
if [[ "$deployed" != "$MOBILEGYM_IMAGE_TAG" ]]; then
  echo "::error::Service reports commit $deployed, expected $MOBILEGYM_IMAGE_TAG"
  exit 1
fi
trap - EXIT
echo "MobileGym $deployed is serving at $url"
