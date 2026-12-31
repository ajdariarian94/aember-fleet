# aember-fleet

Keeps a fleet of [aember](https://github.com/ajdariarian94/aember) devices
([website](https://ajdariarian94.github.io/aember-website/)) at the versions
you choose, for their containers and for aember's system itself: signed
releases, rollout per group or device, and automatic rollback on the device
when a new version doesn't stay up.

```
admin ── aember-fleet CLI ──► server (Docker: FastAPI + SQLite, TLS)
           signs releases          ▲  HTTPS (device login: aember-auth)
                                   │
device:  aember-auth ◄── socket ── aember-fleet-agent ──► aember-containerd (containers)
                                                     └──► aember-updated (A/B system)
```

- `server/`: the fleet server and the admin CLI (Python).
- the rest: the agent, a small C++ container on the device. It reaches the
  server only through [aember-auth](https://github.com/ajdariarian94/aember-auth),
  so it never holds the device key or TLS.

A container release is its `.aember` package; a system release is aember's
`.aember-os` image under the name `aember-os`. The agent checks the release
signature, downloads, has aember-containerd (or aember-updated) install it,
watches it, and rolls back what doesn't stay up.

## Server

```bash
docker build -t aember-fleet server
docker run --rm -u $(id -u) -v $PWD/fleet:/w aember-fleet \
    --data /w/data init --name fleet.example --ip 192.0.2.10 --release-key /w/release.key
docker run -d -p 8443:8443 -u $(id -u) -v $PWD/fleet/data:/data aember-fleet
```

Keep `release.key` off the server. Log in (the first start creates the
user `admin` with the password `admin`, which must be changed before
anything else; `init --admin-password` sets one instead), then claim
devices by the code they show:

```bash
aember-fleet login                     # asks the password; session in ~/.config/aember-fleet
aember-fleet passwd                    # required after admin/admin
aember-fleet devices                   # unclaimed ones list their claim_code
aember-fleet claim K7QF-29XM --group home
aember-fleet user-add anna --role viewer   # admins change things, viewers look
```

For customers, one server each with its own address, CA, release key pair
and users, behind Caddy for a browser-trusted certificate:
[deploy/README.md](deploy/README.md) (`deploy/new-customer.sh NAME DOMAIN`).

Or in a browser: `https://<server>:8443/` is the same as a page (log in,
change the password, claim by code, see each device's state and versions and,
under Details, every service and container it runs,
upload a signed release, update a container on one device with its Update button,
assign releases to a group or device, manage users). The page takes the
`.aember-release` file that aember-build-helper's `aember sign` writes: the
release key stays on your machine. The page is static
(`server/aember_fleet/web/`, no build step) on the same API; its session
lasts while the tab is open.

A device without a join token in its `auth.json` (every device flashed
from the same image, the server built in) enrolls *unclaimed*: it can't
fetch anything until it is claimed, and is forgotten after 7 days. Wrong
claim codes are limited to 10 a minute (a code has 40 bits). Join tokens
still enroll a device straight into a group (factory batches), and
`--data`'s admin token still works for scripts:

```bash
aember-fleet join-token --group lab --uses 10
aember-fleet upload aember-stats.aember --container aember-stats --version 2 \
    --arch x64-poky-linux --release-key release.key
aember-fleet assign aember-stats 2 --group lab      # or --device <id>
aember-fleet devices
```

### On your own machine

`tools/dev-server.sh up` starts a server on <https://localhost:8443> (only
Docker needed) and writes what a device and an app's release need to
`build/dev-server/`. The rest happens in the other repositories:

```bash
tools/dev-server.sh up                     # here
../aember/tools/fleet-device.sh            # aember: an OS without apps, in QEMU
# an app's repository: build and sign it, then upload the file on the page
source ../aember-fleet/build/dev-server/keys.env
aember-cli/run.py all && aember-cli/run.py sign --version 0.2.0
```

## On a device

Install aember-auth and the agent into the board's overlay
(`aember-cli/run.py install -a <arch> ../aember` in both repos), then add
aember-auth's `auth.json` and `ca.pem`, and `etc/aember/fleet/fleet.json`:

```json
{"release_public_key": "<data/release.pub>", "arch": "x64-poky-linux", "health_seconds": 20}
```

**Containers the image doesn't have** can be installed on a claimed device:
under Details on the page (Install container, Remove), or with `assign` and
`aember-fleet remove aember-stats --device <id>`. The device checks both
signatures, watches the new container for `health_seconds` and removes it
again if it doesn't stay up. So an image with only aember-auth and the agent
is enough to start with. Good to know:

- A group's assignment installs the container on every device in the group.
- Only added containers can be removed, not the image's own. Data the app
  saved in its own folders on the device stays.
- `"allowed_containers": ["aember-stats"]` in fleet.json limits what can be
  added to a device (default: anything signed with the release key).
- It needs an aember with containerd's `add` (after v0.15.0); an older one
  reports an error and changes nothing.
- An added container doesn't wait for services (containers.json `services`):
  after a reboot it may start before the network is up.

**Control.** Under Details an admin can restart or turn off the device, and
start, stop or restart a container (`aember-fleet command <id> reboot`,
`... stop aember-stats`). The device does it once, at its next check-in; one
that is away for 15 minutes never does it. Activity (`aember-fleet commands`)
shows who asked for what and how it went. A stopped container stays stopped
after a reboot and isn't updated until it is started. A device that is off
can only be switched on by hand. aember-auth and the agent can't be stopped.

**Rollout** picks a release and a whole group or single devices, and shows how
far each one is.

## Build and test

```bash
git submodule update --init
aember-cli/run.py test                                    # agent unit tests
docker build -f server/Dockerfile.test -t aember-fleet-test server && docker run --rm aember-fleet-test
AEMBER_IMAGE=packed tools/e2e.sh                          # server + QEMU device
```

Details (the update's steps and its TLA+ model, property tests, fuzzing,
the end-to-end scenarios): [AGENTS.md](AGENTS.md).
