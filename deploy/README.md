# A fleet server per customer

Each customer gets their own server: their own address, their own CA (their
devices trust only it), their own release key pair (the private half stays
with them; their devices verify with the public half) and their own users.
Nothing is shared between customers.

## What you need

- A small Linux machine per customer (a VPS with 1 GB is plenty) with Docker
  and the compose plugin.
- A DNS name pointing at it, e.g. `fleet.customer.com`.
- Ports open: 80 and 443 (people, the web page; Caddy gets a Let's Encrypt
  certificate) and the device port, 8443 by default (devices connect
  straight to the server, pinned to its own CA).

## Set up a customer

On that machine, in a checkout of aember-fleet:

```bash
deploy/new-customer.sh acme fleet.acme.com      # NAME DOMAIN [DEVICE_PORT]
cd customers/acme && docker compose up -d
```

`customers/acme/` then has:

| | |
|---|---|
| `ADMIN.txt` | the first admin's password (random). Log in at `https://fleet.acme.com/`, then delete the file. |
| `keys/release.key` | the customer's **release private key**: it signs their releases. Hand it over and delete it from the machine; it never belongs on the server. |
| `device/` | what their devices are flashed with: `auth.json` → `/etc/aember/auth/auth.json`, `ca.pem` → `/etc/aember/auth/ca.pem`, `fleet.json` → `/etc/aember/fleet/fleet.json` (set `arch`). Devices then enroll unclaimed and show a claim code. |
| `data/` | the server's state: **back it up**. Losing `data/tls` means re-flashing every device with a new CA. |

Their own containers are signed with their own package key too (aember's
`aember package keygen`); its `.pub` goes into their board's
`/etc/aember/keys/` next to aember's release key.

## People and security

- Users are admins (change things) or viewers (see everything, change
  nothing). Admins add them on the web page or with `aember-fleet
  user-add NAME --role viewer`. A new user, or one whose password an admin
  reset, chooses their own password at the first login; until then nothing
  else works.
- A server set up without `--admin-password` has `admin`/`admin`, which
  must be changed at the first login.
- Failed logins: 5 per user name and 20 per address within 15 minutes, then
  `429` until the window passes. Behind Caddy the visitor's address comes
  from `X-Forwarded-For`, believed only from Caddy (`serve
  --trusted-proxy`); the device port ignores it.
- A new password ends the user's other sessions.
- Uploading releases needs the release private key, which the server never
  has: a broken-into server can't push its own releases.

## Updating

```bash
git pull && cd customers/acme && docker compose up -d --build
```

The database is migrated on start.
