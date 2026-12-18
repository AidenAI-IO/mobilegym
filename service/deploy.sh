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

health_commit() {
  curl --noproxy '*' -fsS --max-time 5 "$url/health" |
    python3 -c 'import json, sys; h = json.load(sys.stdin)
if h.get("status") == "ok" and not h.get("draining"): print(h["commit"])'
}

up() {
  "${compose[@]}" up -d --no-build --pull never --force-recreate --wait --wait-timeout 180
}

# Save the image IDs before a pull can move local tags. A manual recovery is
# a host-only decision. Never infer permission to discard leases from a 404.
force=${MOBILEGYM_FORCE_DEPLOY:-0}
api=$("${compose[@]}" ps -q api)
web=$("${compose[@]}" ps -q web)
if [[ -n "$api" && -n "$web" ]]; then
  api_id=$(docker inspect -f '{{.Image}}' "$api")
  web_id=$(docker inspect -f '{{.Image}}' "$web")
  prefix=${MOBILEGYM_IMAGE_PREFIX:-ghcr.io/aidenai-io/mobilegym}
  if [[ "$force" != 1 && "$MOBILEGYM_IMAGE_TAG" =~ ^[0-9a-f]{40}$ &&
        "$(docker inspect -f '{{.Config.Image}} {{.State.Health.Status}}' "$api")" == "$prefix-api:$MOBILEGYM_IMAGE_TAG healthy" &&
        "$(docker inspect -f '{{.Config.Image}} {{.State.Health.Status}}' "$web")" == "$prefix-web:$MOBILEGYM_IMAGE_TAG healthy" &&
        "$(health_commit)" == "$MOBILEGYM_IMAGE_TAG" ]]; then
    echo "MobileGym $MOBILEGYM_IMAGE_TAG is already healthy"
    exit 0
  fi
fi

"${compose[@]}" pull --quiet
if [[ -n "$api" && "$force" != 1 ]]; then
  [[ -n "$web" ]] || { echo "::error::Missing web container. Inspect the host before manual recovery."; exit 1; }
  deadline=$((SECONDS + drain_timeout))
  trap 'drain DELETE >/dev/null || true' EXIT
  while :; do
    if ! usage=$(drain POST); then
      echo "::error::Cannot drain the API. Check connectivity, version and deploy key before manual recovery."
      exit 1
    fi
    busy=$(python3 -c 'import json, sys
usage = json.load(sys.stdin)
print(usage["active"] + usage["opening"] + usage["closing"] - usage["failed_cleanup"])' <<< "$usage")
    (( busy == 0 )) && break
    if (( SECONDS >= deadline )); then
      echo "::error::Leaving the current service running with $busy busy phones"
      exit 1
    fi
    echo "Waiting for $busy leased phone(s) to be released"
    sleep 10
  done
  # Stop this exact, idle API while the last drain is fresh. Compose can take
  # longer than the drain TTL to create its replacement. A heartbeat against
  # the shared port could accidentally drain the new API.
  docker stop --time 45 "$api" >/dev/null
elif [[ -n "$api" ]]; then
  echo "::warning::Host administrator requested replacement without draining leases"
fi

if [[ -n "${api_id:-}" ]]; then
  rollback() {
    echo "::error::Replacement failed. Restoring the previous image pair."
    # Use the exact old content even when the old tag was latest.
    export MOBILEGYM_IMAGE_PREFIX=mobilegym-recovery
    export MOBILEGYM_IMAGE_TAG="${api_id:7:12}-${web_id:7:12}"
    docker image tag "$api_id" "$MOBILEGYM_IMAGE_PREFIX-api:$MOBILEGYM_IMAGE_TAG"
    docker image tag "$web_id" "$MOBILEGYM_IMAGE_PREFIX-web:$MOBILEGYM_IMAGE_TAG"
    up
  }
  trap rollback EXIT
fi

up
deployed=$(health_commit)
if [[ "$deployed" != "$MOBILEGYM_IMAGE_TAG" ]]; then
  echo "::error::Service reports commit $deployed, expected $MOBILEGYM_IMAGE_TAG"
  exit 1
fi
trap - EXIT
echo "MobileGym $deployed is serving at $url"
