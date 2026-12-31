#!/usr/bin/env bash
# A fleet server on this machine, for development and demos. Any terminal
# with Docker. It starts no device and builds no app: aember boots devices
# (its tools/fleet-device.sh), an app's repository makes its release.
#
#   tools/dev-server.sh up         build and start it: https://localhost:8443
#                                  (admin / admin, then choose a password)
#   tools/dev-server.sh down       stop it (its data stays)
#   tools/dev-server.sh reset      stop it and forget devices, uploads, users
#                                  and keys
#   tools/dev-server.sh admin ARGS...   aember-fleet's commands, e.g. devices,
#                                  claim K7QF-29XM --group home, commands
#
# `up` writes what the other repositories need into build/dev-server/ (git
# ignores it; new after each reset):
#   overlay/      this server's address, CA and public key for a device image:
#                 aember app pack --board fleet --overlay <this directory>
#   release.key   signs releases for this server, and their packages for the
#                 devices with that overlay. Only for this server.
#   keys.env      `source` it: `aember all` and `aember sign` in an app's
#                 repository then sign with release.key
#
# $FLEET_PORT: another port, next to the first server (own data, and
# build/dev-server-<port>/). $FLEET_ARCH: the devices' architecture.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
port="${FLEET_PORT:-8443}"
arch="${FLEET_ARCH:-x64-poky-linux}"
suffix=""
[ "$port" = 8443 ] || suffix="-$port"
name="aember-fleet-demo$suffix"
out="$here/build/dev-server$suffix"

say() { printf '\033[1mdev-server:\033[0m %s\n' "$*"; }
running() { [ -n "$(docker ps -q -f "name=^${name}$")" ]; }
admin() {  # with the server's own admin token: no login
  docker exec "$name" aember-fleet --data /data \
    --server "https://127.0.0.1:$port" "$@"
}

start() {
  say "building the server image"
  docker build -q -t aember-fleet "$here/server" >/dev/null
  # A server from before a git pull is replaced; its data stays.
  if running && [ "$(docker inspect -f '{{.Image}}' "$name")" != \
      "$(docker image inspect -f '{{.Id}}' aember-fleet)" ]; then
    say "the running server is an older build: restarting it (its data stays)"
    docker rm -f "$name" >/dev/null
  fi
  if ! running; then
    # The CA, users, devices and the release key live in Docker volumes.
    docker run -d --rm --name "$name" --network host \
      -v "$name-data:/data" -v "$name-keys:/keys" \
      --entrypoint sh aember-fleet -c "
        test -f /data/tls/ca.crt || aember-fleet --data /data init \
          --name localhost --ip 127.0.0.1 --ip 10.0.2.2 \
          --release-key /keys/release.key >/dev/null
        exec aember-fleet --data /data serve --port $port" >/dev/null
  fi
  for _ in $(seq 60); do
    admin devices >/dev/null 2>&1 && return 0
    sleep 1
  done
  docker logs --tail 30 "$name" >&2 || true
  echo "the server didn't come up" >&2
  exit 1
}

export_files() {
  local etc="$out/overlay/etc/aember"
  rm -rf "$out"
  mkdir -p "$etc/auth" "$etc/fleet" "$etc/keys"
  docker exec "$name" cat /data/tls/ca.crt >"$etc/auth/ca.pem"
  # QEMU reaches this machine at 10.0.2.2; the certificate is for localhost.
  cat >"$etc/auth/auth.json" <<JSON
{
  "server": "https://localhost:$port",
  "connect": "10.0.2.2",
  "ca": "/etc/aember-auth/ca.pem",
  "name": "qemu-device"
}
JSON
  docker exec "$name" cat /data/release.pub >"$etc/keys/dev-server.pub"
  cat >"$etc/fleet/fleet.json" <<JSON
{
  "release_public_key": "$(tr -d '\n' <"$etc/keys/dev-server.pub")",
  "arch": "$arch",
  "health_seconds": 20
}
JSON
  (umask 077 && docker exec "$name" cat /keys/release.key >"$out/release.key")
  # Works from every place the workspace is mounted at (host, dev container).
  cat >"$out/keys.env" <<'SH'
_key="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)/release.key"
export AEMBER_PACKAGE_KEY="$_key" AEMBER_RELEASE_KEY="$_key"
unset _key
SH
}

case "${1:-}" in
  up)
    start
    export_files
    say "https://localhost:$port  (admin / admin the first time)"
    say "device overlay and release key: $out" ;;
  down)
    docker rm -f "$name" >/dev/null 2>&1 || true
    say "stopped (its data stays)" ;;
  reset)
    docker rm -f "$name" >/dev/null 2>&1 || true
    docker volume rm "$name-data" "$name-keys" >/dev/null 2>&1 || true
    rm -rf "$out"
    say "stopped, its data forgotten" ;;
  admin)
    shift
    running || { echo "the server isn't running: tools/dev-server.sh up" >&2; exit 1; }
    admin "$@" ;;
  *) sed -n '2,25p' "$0"; exit 2 ;;
esac
