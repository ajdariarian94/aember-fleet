# AGENTS.md

Guidance for AI coding agents working in **aember-fleet**.

## What this is

Container updates for aember fleets (README.md). Two parts:

- `server/`: Python 3.12, FastAPI + SQLite (`store.py`), `security.py`
  (Ed25519 via `cryptography`, HMAC device tokens, the canonical release
  manifest), `app.py` (the API), `cli.py` (`aember-fleet`: init, serve,
  admin commands). Tests: pytest with FastAPI's TestClient, run in Docker
  (`server/Dockerfile.test`); there is no Python venv with these packages
  in the dev container.
- the repository root: the device agent, C++23, built like aember-stats
  with the shared CLI (`aember-cli/run.py` → aember-build-helper's
  `project-cli/`; `TESTS = "sdk"`, `RESOURCES_VERSION =
  "0.1.16"`: mbedTLS and nlohmann/json in the SDK). `updater.h` is the logic
  behind two interfaces (`FleetApi`, `ContainerControl`); `clients.h` has
  the real ones (aember-auth's socket, aember-containerd's control socket);
  the tests use fakes. `fuzz/`: libFuzzer targets for the agent.

`tools/dev-server.sh` runs a local server. It never boots a device or builds
an app: aember builds and boots the OS (its `tools/fleet-device.sh` reads
`build/dev-server/overlay/`), app repositories make releases.

## People (server)

Users are `admin` or `viewer` (store `users`: role, must_change,
generation). A session token names `user:<name>:<generation>`; a new
password bumps the generation and so ends the old sessions. `must_change`
(the default admin/admin, a new user, an admin's reset) allows only
`PUT /api/v1/admin/password` until done. Failed logins: 5 per name, 20 per
address in 15 min (counted before the password check). The address behind
Caddy comes from X-Forwarded-For, trusted only from `serve
--trusted-proxy` (deploy/compose.yml: 172.30.0.2). `deploy/` is one
customer's server (compose + Caddy, `new-customer.sh`); tests:
`server/tests/test_users.py`.

## Interfaces (change both sides together)

- Release manifest: `security.canonical_manifest` (sorted keys, no
  spaces), signed as is; the agent verifies the exact bytes
  (`manifest.cpp`), then container, version and arch, then size and
  SHA-256 of the download.
- Device API paths and JSON: `app.py` and aember-auth's `fleet-client`
  and the agent's `clients.cpp`. The agent sends `?arch=<aember target>`
  with `desired`; aember-auth only knows the CPU.
- The release file `.aember-release` is aember-build-helper's
  (`aember-cli/aember/release.py`): a JSON line with manifest and signature,
  then the package. `web/app.js` takes it apart and uploads with the same
  headers as `aember-fleet upload`; the server checks it.
- The status report (`POST /api/v1/device/status`): `containers` (what the
  fleet assigned and how it went), `system`, and `services` (everything that
  runs, from PID 1's `/host-logs/aember-status.json`: name, type `process` or
  `container`, state; absent from agents up to v0.1.1). The web page joins
  `services` and `containers` by name.
- Removal: an assignment with version '' (`store.REMOVED`; a device's beats
  its group's), sent to the agent as `"remove": [names]`. The agent marks
  containers it can remove with `"added": true` in `services`.
- Commands: `POST /api/v1/admin/command` stores one (table `commands`, also
  the log), `desired` lists it as `"commands": [{id, action, container}]`
  until the device reports `{id, error}` or COMMAND_TTL passed. The agent
  saves an id before it acts, so a command never runs twice; reboot and
  poweroff are reported first, done last. "stop" is containerd's `disable`.
- aember-containerd's control socket (aember `services/containerd/
  include/.../control.h`).
- aember-updated's control socket (aember `services/updated/include/.../
  updated.h`, doc/system-updates.md): system updates. A release named
  `aember-os` is a system image (`.aember-os`); the server's desired state
  carries it as `"system"`, apart from the containers. The agent downloads
  it into `/var/lib/aember/system/` (the data partition), has
  aember-updated write the other slot, reports, then reboots; aember-updated
  commits or the initramfs rolls back, and the agent reports what runs
  (`system`: `current`, `trial`, `rebooting`, `failed`, `error`).

## TLA+ model

`spec/tla/FleetUpdate.tla` is the update's design (power loss at any step,
assignment changes). When the updater's steps change, change the model,
run `spec/tla/check.sh` (Docker, seconds) and keep its README's "Where the
code differs" current. Invariants to keep: the installed version is never
missing (the agent never touches /var/lib/aember/<name>/: aember-containerd
installs and rolls back, `install` / `rollback` on its control socket), the
package is complete in the inbox before it is renamed there, the update is
saved as pending before the install, a pending update is rolled back at
start. A release is a container's `.aember` package (aember's
doc/aember-format.md); it carries two signatures, the fleet's release
signature (manifest, checked by the agent) and the package's own (checked
by containerd against the board's /etc/aember/keys).

## Rules

- Releases: push a `v*` tag; `.github/workflows/release.yml` (aember-build-helper's
  reusable `release-container.yml`) builds the agent for every aember target,
  signs each `.aember` with the `AEMBER_SIGNING_KEY` secret (the release key
  aember's boards trust) and publishes `<name>-<arch>.aember`. The fleet
  server image is not part of it.
- The release private key never goes to the server: the server and the
  devices only verify. Uploads without a valid signature are refused.
- The agent never updates itself. A container the device doesn't have is
  added (containerd's `add`; its list is `/var/lib/aember/containers.json`)
  and removed again if it doesn't stay up or was cut off (`adding` next to
  `pending` in the state file). The image's own containers, aember-auth and
  the agent are never removed.
- Licensing: the agent ships under the Aember License, so it must not link
  GPL code. Ed25519 is Monocypher's (`third_party/monocypher`, vendored
  4.0.2, BSD-2-Clause). SHA-256 is mbedTLS's,
  `src/sha256-mbedtls.cpp` (Apache-2.0; builds against mbedTLS 2.28 and
  3.6): the wolfSSL one (GPL-2.0-only) was removed with
  aember-resources v0.1.16, whose SDK has mbedTLS instead (aember's
  `doc/licensing/`). `cmake/backends.cmake` sets it up for the SDK and fuzz
  builds; CI's `host` job tests it with Ubuntu's mbedTLS 2.28.
- A test that pins down a fixed bug starts with a comment
  `Regression: <the bug>` (`grep -rn "Regression:"` lists them). Every bug
  fix gets one.
- Mutation testing: agent `aember-cli/run.py mutate [-n N] [-f FILE]` (the
  shared mutator from aember-build-helper; report in `build/mutation/`),
  server mutmut 3.8.1 (`server/Dockerfile.mutation`, `server/tools/mutation.py`
  writes a per-module report). Both weekly in CI
  (`.github/workflows/mutation.yml`, survivors in the run summary). Scores
  2026-11-25: agent 83.0% (147 mutants; tests added for the sha256 length
  and base64 padding), server 43% -> 70% (1358 mutants; most of the rest
  are equivalent: SQL keyword case, message texts).
- Fuzzing: `fuzz/run.sh [SECONDS] [TARGET...]` (CI: 60 s per target, the
  `fuzz` job). It is a host build with clang 18 and Ubuntu's mbedTLS and
  nlohmann-json (the SDK has no libFuzzer). Targets: `fuzz_clients` (both
  sockets answering anything), `fuzz_desired`, `fuzz_manifest` (also signed
  with a test key, to reach the JSON checks), `fuzz_agent_config`
  (fleet.json), `fuzz_agent_files` (containers.json and state.json, then a
  round), `fuzz_base64`. A crash gets a fix, a `Regression:` test and its
  input in `fuzz/corpus/<target>/`.
- Property-based tests: `tests/property.h` (`ForAll(name, runs, [](Gen&
  g) {...})`, seeded cases, no framework: the SDK has none; the seed of a
  failing case is printed, `AEMBER_PROPERTY_SEED`/`AEMBER_PROPERTY_RUNS`
  rerun it or run more) in `tests/test_properties.cpp`; the updater's
  fakes are in `tests/world.h` (`FakeControl::on_call` throws to cut the
  agent off at any call: a power loss). The server's are Hypothesis
  (`server/tests/test_properties.py`; JSON from a device may hold NaN and
  Infinity: refused with 422, `finite()` in app.py). When the updater's
  steps change, keep the updater property's invariants in line with
  `spec/tla/FleetUpdate.tla`.
- End-to-end tests: `tests/e2e/fleet.py` (aember system-test scenarios;
  `FleetServer` runs the server image with `--network host`, QEMU reaches it
  at 10.0.2.2; `device_image` puts auth, the agent and their configs into a
  copy of aember's image) run by `tools/e2e.sh`, CI job `e2e`. Change them
  with the agent's behaviour or its log lines (`... didn't stay up: rolling
  back`, `update was interrupted (n), rolling back`). They are also the
  base of a fleet demo (a server and an enrolled device in one go).
- Durability: every rename the update relies on goes through
  `DurableRename` (rename + directory fsync), files are fsync'd before
  their rename. Without the directory sync a power cut lost the `pending`
  mark (caught by `fleet-power-loss`).
- nlohmann/json: `value()` and `get<T>()` throw on another type, and a
  double converted to int out of range is undefined behaviour. JSON from
  outside the process (sockets, the server, files) is read with type
  checks (`Text()`, `Number()`, `IsTrue()` in updater.cpp/clients.cpp); a
  broken entry is skipped, never fatal.
- Commit as Arian Ajdari; branches + PRs; merge when tests pass.
