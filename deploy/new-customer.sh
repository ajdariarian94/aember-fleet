#!/usr/bin/env bash
# A fleet server for one customer: its own address, CA, release key pair and
# admin. Run it on the machine the server will run on (a small VPS per
# customer; DNS of DOMAIN pointing at it, ports 80, 443 and DEVICE_PORT open).
#
#   deploy/new-customer.sh NAME DOMAIN [DEVICE_PORT]
#   cd customers/NAME && docker compose up -d
#
# customers/NAME/ then holds:
#   compose.yml, Caddyfile, .env      the server and Caddy (see compose.yml)
#   data/                             the server's data: back it up (losing
#                                     data/tls means re-flashing every device)
#   keys/release.key                  the customer's release PRIVATE key: it
#                                     signs their releases; give it to them and
#                                     delete it here (never on the server)
#   device/                           what their devices are flashed with:
#                                     auth.json, ca.pem, fleet.json
#   ADMIN.txt                         the first admin password (delete it)
set -euo pipefail

name="${1:?NAME (letters, digits, -)}"
domain="${2:?DOMAIN, e.g. fleet.customer.com}"
device_port="${3:-8443}"
[[ "$name" =~ ^[a-z0-9][a-z0-9-]{0,30}$ ]] || { echo "NAME: a-z, 0-9, -" >&2; exit 2; }

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
dir="${CUSTOMERS_DIR:-$here/../customers}/$name"
[ -e "$dir" ] && { echo "$dir exists" >&2; exit 1; }
mkdir -p "$dir/data" "$dir/keys" "$dir/device"
chmod 700 "$dir/keys"

echo "building the server image"
docker build -q -t aember-fleet "$here/../server" >/dev/null

password="$(head -c 18 /dev/urandom | base64 | tr -d '/+=' | head -c 20)"
docker run --rm -v "$dir/data:/data" -v "$dir/keys:/keys" aember-fleet \
  --data /data init --name "$domain" --release-key /keys/release.key \
  --admin-password "$password" >/dev/null
# The container wrote them as root: give them to whoever runs this.
docker run --rm -v "$dir:/c" --entrypoint chown aember-fleet -R "$(id -u):$(id -g)" /c
chmod 600 "$dir/keys/release.key"

cp "$here/compose.yml" "$here/Caddyfile" "$dir/"
cat >"$dir/.env" <<EOF
CUSTOMER=$name
FLEET_DOMAIN=$domain
DEVICE_PORT=$device_port
FLEET_SOURCE=$(cd "$here/../server" && pwd)
EOF

cp "$dir/data/tls/ca.crt" "$dir/device/ca.pem"
cat >"$dir/device/auth.json" <<EOF
{
  "server": "https://$domain:$device_port",
  "ca": "/etc/aember/auth/ca.pem",
  "name": "device"
}
EOF
cat >"$dir/device/fleet.json" <<EOF
{
  "release_public_key": "$(tr -d '\n' <"$dir/data/release.pub")",
  "arch": "aarch64-poky-linux",
  "health_seconds": 60
}
EOF
printf 'user: admin\npassword: %s\n' "$password" >"$dir/ADMIN.txt"
chmod 600 "$dir/ADMIN.txt"

cat <<EOF

Customer $name: $dir
  start:        cd $dir && docker compose up -d
  web page:     https://$domain/   (user admin, password in ADMIN.txt)
  devices:      https://$domain:$device_port  (their board: device/auth.json ->
                /etc/aember/auth/auth.json, device/ca.pem -> /etc/aember/auth/ca.pem,
                device/fleet.json -> /etc/aember/fleet/fleet.json; set "arch")
  release key:  $dir/keys/release.key  (the customer's private key: hand it
                over, then delete it here; they upload with
                aember-fleet --server https://$domain:$device_port upload ... --release-key)
  back up:      $dir/data
EOF
