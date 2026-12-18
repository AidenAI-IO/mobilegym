#!/bin/bash
# Install as a root-owned SSH forced command. Never execute code from stdin.
set -euo pipefail
umask 077
cd /data/mobilegym
# Keep the SSH input bounded even if the caller disconnects.
IFS= read -rt 15 -n 80 revision
if [[ "$revision" == check ]]; then
  curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:9090/health
  echo
  exit 0
fi
[[ "$revision" =~ ^[0-9a-f]{40}$ ]] || { echo "Invalid image revision" >&2; exit 1; }
IFS= read -rt 15 -n 256 actor
IFS= read -rt 15 -n 4096 token
[[ "$actor" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*(\[bot\])?$ && -n "$token" ]]
exec 9>release.lock
flock -n 9 || { echo "A deployment is already running" >&2; exit 1; }

# Permit earlier main releases for rollback. The repo is public.
base=$(curl -fsS --retry 2 --max-time 20 \
  "https://api.github.com/repos/AidenAI-IO/mobilegym/compare/$revision...main?per_page=1" |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["merge_base_commit"]["sha"])')
[[ "$base" == "$revision" ]] || { echo "Revision is outside main" >&2; exit 1; }

DOCKER_CONFIG=$(mktemp -d /run/mobilegym-registry.XXXXXXXX)
export DOCKER_CONFIG
trap 'rm -rf -- "${DOCKER_CONFIG:?}"' EXIT
printf '%s' "$token" | docker login ghcr.io -u "$actor" --password-stdin
unset token
set -a
. ./service.env
set +a
# Recovery without draining is reserved for an interactive host administrator.
unset MOBILEGYM_FORCE_DEPLOY
export MOBILEGYM_IMAGE_TAG="$revision" MOBILEGYM_COMMIT="$revision"
export MOBILEGYM_IMAGE_PREFIX=ghcr.io/aidenai-io/mobilegym
release="releases/$revision"
install -d -m 700 "$release/service"
# Only the administrator can change the Compose files and deployment script.
install -m 600 host/service/compose{,.host}.yaml "$release/service/"
(cd "$release" && /data/mobilegym/host/service/deploy.sh)
sed -E '/^MOBILEGYM_(IMAGE_TAG|IMAGE_PREFIX|COMMIT)=/d' service.env > service.env.new
printf 'MOBILEGYM_IMAGE_PREFIX=%s\nMOBILEGYM_IMAGE_TAG=%s\nMOBILEGYM_COMMIT=%s\n' \
  "$MOBILEGYM_IMAGE_PREFIX" "$revision" "$revision" >> service.env.new
mv -f service.env.new service.env
ln -sfn "$release" current.new
mv -Tf current.new current
