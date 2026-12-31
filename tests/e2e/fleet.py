"""
End-to-end tests of aember-fleet: the fleet server (its Docker image) and a
device (aember's packed image in QEMU) with aember-auth and the
aember-fleet-agent installed.

They are aember system-test scenarios, loaded by aember's CLI:

    aember systemtest --scenarios <this file> \\
        --input auth=<aember-auth bundle> --input agent=<agent bundle> \\
        --input server-image=aember-fleet

`tools/e2e.sh` builds the inputs and runs this (README "End-to-end tests").
The bundles are what `aember-cli/run.py pack -a x64-poky-linux` writes
(build/aember-out/<arch>/<name>/). QEMU reaches the server on the host at
10.0.2.2, so the server runs in the host's network namespace (`--network
host`, like the container this runs in).

`FleetServer` and `device_image` are also what a fleet demo needs: a server
and an enrolled device in one go.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

from aember.steps.packaging.system import is_ab_disk
from aember.steps.testing.system.scenarios import (
    TEST_KEY_SEED,
    System,
    derived_system_image,
    scenario,
    wait_all_running,
)
from aember.steps.testing.system.vm import Vm
from aember.utils import aember_package, ed25519

ARCH = "x64-poky-linux"
GROUP = "e2e"
# The certificate's name: the device checks it (SNI + name), but connects
# to QEMU's host address (auth.json "connect").
SERVER_NAME = "fleet.test"
HOST_FROM_QEMU = "10.0.2.2"
POLL_INTERVAL = 5  # s; the server tells the agents
HEALTH_SECONDS = 10  # how long a new version must stay up

# The container the fleet updates: aember-stats, in every aember image.
APP = "aember-stats"
APP_IMAGE = f"/var/lib/aember/{APP}/image.squashfs"  # installed package
VERSION_FILE = "fleet-e2e-version"  # marks a test release in its rootfs
AGENT_LOG = "/var/log/aember-container-aember-fleet-agent.log"
AGENT_STATE = "/var/lib/aember-fleet/state.json"
AUTH_DEVICE = "/var/lib/aember-auth/device.json"

UP_TIMEOUT = 120
ENROLL_TIMEOUT = 90
UPDATE_TIMEOUT = 120


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FleetServer:
    """The fleet server in a Docker container on the host network: `init`
    (CA, server certificate, admin token, release key) and `serve`. Admin
    commands run in the container (`aember-fleet ...`), the release key
    never leaves it."""

    def __init__(self, image: str, poll_interval: int = POLL_INTERVAL) -> None:
        self.image = image
        self.port = _free_port()
        self.name = f"aember-fleet-e2e-{os.getpid()}-{self.port}"
        self.poll_interval = poll_interval

    @property
    def url(self) -> str:
        return f"https://{SERVER_NAME}:{self.port}"

    def __enter__(self) -> FleetServer:
        script = (
            "mkdir -p /keys && aember-fleet --data /data init "
            f"--name {SERVER_NAME} --ip 127.0.0.1 --ip {HOST_FROM_QEMU} "
            "--release-key /keys/release.key >/dev/null && "
            f"exec aember-fleet --data /data serve --port {self.port}"
        )
        subprocess.run(
            ["docker", "run", "-d", "--rm", "--name", self.name]
            + ["--network", "host", "--entrypoint", "sh"]
            + ["-e", f"AEMBER_FLEET_POLL_INTERVAL={self.poll_interval}"]
            + [self.image, "-c", script],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 60
        while True:
            try:
                self.admin("devices")
                return self
            except (subprocess.CalledProcessError, json.JSONDecodeError):
                if time.monotonic() > deadline:
                    raise AssertionError(
                        f"fleet server didn't come up:\n{self.logs()}"
                    ) from None
                time.sleep(1)

    def __exit__(self, *exc: object) -> None:
        subprocess.run(
            ["docker", "rm", "-f", self.name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def logs(self) -> str:
        out = subprocess.run(
            ["docker", "logs", "--tail", "50", self.name],
            capture_output=True,
            text=True,
        )
        return out.stdout + out.stderr

    def exec(self, *args: str) -> str:
        return subprocess.run(
            ["docker", "exec", self.name, *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def admin(self, *args: str) -> dict:
        out = self.exec(
            "aember-fleet",
            "--data",
            "/data",
            "--server",
            f"https://127.0.0.1:{self.port}",
            *args,
        )
        return json.loads(out)

    def file(self, path: str) -> str:
        return self.exec("cat", path)

    def join_token(self, uses: int = 1) -> str:
        return self.admin("join-token", "--group", GROUP, "--uses", str(uses))["token"]

    def upload(self, package: Path, container: str, version: str) -> None:
        """Upload a release: the container's .aember package."""
        inside = f"/tmp/{container}-{version}.aember"
        subprocess.run(
            ["docker", "cp", str(package), f"{self.name}:{inside}"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        self.admin(
            "upload",
            inside,
            "--container",
            container,
            "--version",
            version,
            "--arch",
            ARCH,
            "--release-key",
            "/keys/release.key",
        )

    def assign(self, container: str, version: str) -> None:
        self.admin("assign", container, version, "--group", GROUP)

    def devices(self) -> list[dict]:
        return self.admin("devices")["devices"]

    def system_status(self) -> dict:
        """What the (only) device last reported for its system."""
        for device in self.devices():
            return (device.get("status") or {}).get("system") or {}
        return {}

    def container_status(self, container: str) -> dict:
        """What the (only) device last reported for @p container."""
        for device in self.devices():
            for c in (device.get("status") or {}).get("containers", []):
                if c.get("name") == container:
                    return c
        return {}


def device_image(
    system: System,
    server: FleetServer,
    label: str,
    extra: dict | None = None,
    join: bool = True,
) -> Path:
    """A copy of the packed image with aember-auth and the agent installed
    and set up for @p server (a join token for one device, or @p join False:
    it waits to be claimed); @p extra: more files (path in the image ->
    content)."""
    files = {
        **(extra or {}),
        "/etc/aember/auth/auth.json": json.dumps(
            {
                "server": server.url,
                "connect": HOST_FROM_QEMU,
                "ca": "/etc/aember-auth/ca.pem",
                **({"join_token": server.join_token()} if join else {}),
                "name": f"e2e-{label}",
            },
            indent=2,
        ),
        "/etc/aember/auth/ca.pem": server.file("/data/tls/ca.crt"),
        "/etc/aember/fleet/fleet.json": json.dumps(
            {
                "release_public_key": server.file("/data/release.pub").strip(),
                "arch": ARCH,
                "health_seconds": HEALTH_SECONDS,
            },
            indent=2,
        ),
    }
    bundles = [Path(system.input("auth")), Path(system.input("agent"))]
    return system.image_with_containers(bundles, files, label)


class AppVersion:
    """A test release of aember-stats. (A plain class: this file is loaded by
    `aember systemtest --scenarios` without being a module in sys.modules,
    where @dataclass can't resolve its annotations.)"""

    def __init__(self, package: Path, image: Path) -> None:
        self.package = package  # the release: <work>/<version>/aember-stats.aember
        self.image = image  # the SquashFS in it (what the device installs)


def without_host_hooks(lxc: str) -> tuple[str, list[str]]:
    """@p lxc without lxc.hook.* / lxc.include lines (aember's containerd
    refuses them in unsigned packages), and the bind-mount sources under
    /run or /var/lib a hook created, as host_dirs (what containerd now
    creates before the start).

    Regression: an image whose aember-stats still had its pre-start hook
    made every derived (unsigned) version fail to install."""
    kept, dirs, hooked = [], [], False
    for line in lxc.splitlines():
        key = line.split("=", 1)[0].strip()
        if key.startswith("lxc.hook.") or key == "lxc.include":
            hooked = True
            continue
        kept.append(line)
        if key == "lxc.mount.entry" and "optional" not in line:
            src = line.split("=", 1)[1].split()[0]
            if src.startswith(("/run/", "/var/lib/")):
                dirs.append(src)
    return "\n".join(kept) + "\n", dirs if hooked else []


def app_versions(system: System, versions: dict[str, bool]) -> dict[str, AppVersion]:
    """aember-stats packages derived from the installed one (version -> runs
    or not): each rootfs gets /fleet-e2e-version; one that doesn't run has a
    command that doesn't exist, so it exits at once. Unsigned: aember's
    boards allow that."""
    work = system.log_dir / f"{system.name}-app"
    shutil.rmtree(work, ignore_errors=True)
    original = system.image_copy_out(APP_IMAGE, work / "original.squashfs")
    config = system.container_config(APP)
    lxc, host_dirs = without_host_hooks(
        system.image_file(f"/var/lib/aember/{APP}/lxc.container.conf") or ""
    )
    have = config.get("host_dirs", [])
    paths = {d if isinstance(d, str) else d.get("path") for d in have}
    if missing := [d for d in host_dirs if d not in paths]:
        config = dict(config, host_dirs=[*have, *missing])
    root = work / "root"
    subprocess.run(
        ["unsquashfs", "-no-xattrs", "-d", str(root), str(original)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    out = {}
    for version, runs in versions.items():
        (root / VERSION_FILE).write_text(f"{APP} v{version}\n")
        image = work / f"{APP}-{version}.squashfs"
        subprocess.run(
            ["mksquashfs", str(root), str(image), "-all-root", "-noappend"]
            + ["-comp", "xz", "-quiet"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        cfg = dict(config)
        if not runs:
            cfg["command"] = ["/fleet-e2e-missing-program"]
        package = work / version / f"{APP}.aember"
        package.parent.mkdir(parents=True)
        aember_package.write_package(package, cfg, lxc, image)
        out[version] = AppVersion(package, image)
    return out


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def device_app_sha(vm: Vm) -> str:
    return vm.sh(f"sha256sum {APP_IMAGE}").split()[0]


def running_app_version(vm: Vm) -> str:
    """The version file of the running aember-stats (its rootfs is the
    mounted image)."""
    code, out = vm.run(f"cat /var/lib/aember/containers/{APP}/{VERSION_FILE}")
    return out if code == 0 else ""


def wait_enrolled(server: FleetServer, vm: Vm) -> dict:
    """The device enrolled, logged in and reported (the agent's status
    arrives through aember-auth)."""

    def reported() -> dict | None:
        devices = server.devices()
        if len(devices) == 1 and devices[0].get("status"):
            return devices[0]
        return None

    try:
        return vm.wait_until(reported, ENROLL_TIMEOUT, "device enrolled and reported")
    except AssertionError as e:
        raise AssertionError(f"{e}\n--- fleet server ---\n{server.logs()}") from None


def wait_services(server: FleetServer, vm: Vm) -> None:
    """The device reports what it runs: services and containers."""
    want = {
        ("aember-netd", "process"),
        ("aember-containerd", "process"),
        (APP, "container"),
        ("aember-fleet-agent", "container"),
    }

    def running() -> bool:
        status = server.devices()[0].get("status") or {}
        return want <= {
            (s["name"], s["type"])
            for s in status.get("services", [])
            if s["state"].lower() == "running"
        }

    try:
        vm.wait_until(running, 60, "services and containers in the report")
    except AssertionError as e:
        raise AssertionError(f"{e}\n{diagnostics(server, vm)}") from None


def wait_status(server: FleetServer, vm: Vm, version: str, states: set[str]) -> dict:
    """The device reports aember-stats at @p version in one of @p states."""

    def check() -> dict | None:
        c = server.container_status(APP)
        if c.get("version") == version and c.get("state") in states:
            return c
        return None

    try:
        return vm.wait_until(
            check,
            UPDATE_TIMEOUT,
            f"{APP} {version} {'/'.join(sorted(states))} on the server",
        )
    except AssertionError as e:
        raise AssertionError(f"{e}\n{diagnostics(server, vm)}") from None


def diagnostics(server: FleetServer, vm: Vm) -> str:
    """What the server and the agent say, for a failure message."""
    _, log = vm.run(f"tail -n 30 {AGENT_LOG}")
    _, state = vm.run(f"cat {AGENT_STATE}")
    devices = json.dumps(server.devices(), indent=1)
    return (
        f"--- agent log ---\n{log}\n--- agent state ---\n{state}\n"
        f"--- server devices ---\n{devices}\n--- server log ---\n{server.logs()}"
    )


def boot_up(system: System, vm: Vm) -> None:
    """Up: the packed services and containers, and auth and the agent
    (added to this image's containers.json) run."""
    vm.wait_ready(UP_TIMEOUT)
    vm.open_shell()
    wait_all_running(system, vm)
    vm.wait_until(
        lambda: all(
            vm.states().get(n) == "running"
            for n in ("aember-auth", "aember-fleet-agent")
        ),
        UP_TIMEOUT,
        "aember-auth and aember-fleet-agent running",
    )


@scenario(
    "fleet-update",
    "Enroll over TLS; a signed aember-stats v2 is installed; a v3 that exits "
    "at once is rolled back to v2 and marked failed",
)
def fleet_update(system: System) -> None:
    images = app_versions(system, {"2": True, "3": False})
    with FleetServer(system.input("server-image")) as server:
        image = device_image(system, server, system.name)
        with system.boot(rootfs=image) as vm:
            boot_up(system, vm)
            device = wait_enrolled(server, vm)
            wait_services(server, vm)
            if vm.run(f"test -s {AUTH_DEVICE}")[0] != 0:
                raise vm.fail(f"no {AUTH_DEVICE} after enrolling")
            if device["group"] != GROUP or device["arch"] != ARCH:
                raise vm.fail(f"enrolled as {device}")

            # v2: downloaded, checked, swapped in, stays up.
            server.upload(images["2"].package, APP, "2")
            server.assign(APP, "2")
            wait_status(server, vm, "2", {"updated", "current"})
            if device_app_sha(vm) != sha256(images["2"].image):
                raise vm.fail("the device's aember-stats image isn't v2")
            vm.wait_until(
                lambda: "aember-stats v2" in running_app_version(vm),
                30,
                "aember-stats runs v2",
            )
            vm.wait_until(
                lambda: vm.states().get(APP) == "running", 60, f"{APP} running"
            )

            # v3 exits at once: rolled back to v2, never tried again.
            server.upload(images["3"].package, APP, "3")
            server.assign(APP, "3")
            status = wait_status(server, vm, "2", {"rolled-back", "failed"})
            if "3" not in status.get("failed_versions", []):
                raise vm.fail(f"v3 isn't marked failed: {status}")
            if device_app_sha(vm) != sha256(images["2"].image):
                raise vm.fail("after the rollback the image isn't v2")
            vm.wait_until(
                lambda: vm.states().get(APP) == "running",
                60,
                f"{APP} running again (v2)",
            )
            log = vm.sh(f"cat {AGENT_LOG}")
            if "3 didn't stay up: rolling back" not in log:
                raise vm.fail(f"no rollback in the agent's log:\n{log}")
            # Next round: still v2, v3 refused without another try.
            wait_status(server, vm, "2", {"failed"})


@scenario(
    "fleet-power-loss",
    "Power is cut while a new aember-stats is on trial; after the reboot the "
    "agent rolls back the half-done update, the image is never lost, and the "
    "update then goes through",
)
def fleet_power_loss(system: System) -> None:
    images = app_versions(system, {"2": True})
    with FleetServer(system.input("server-image")) as server:
        # Its own disk, booted twice: the second boot sees what the first
        # one left (no -snapshot).
        image = device_image(system, server, system.name)
        original = None
        with system.boot(rootfs=image, snapshot=False) as vm:
            boot_up(system, vm)
            wait_enrolled(server, vm)
            original = device_app_sha(vm)
            server.upload(images["2"].package, APP, "2")
            server.assign(APP, "2")

            # The update is pending (saved before the container stops) and
            # v2 on trial for HEALTH_SECONDS: cut the power now.
            def pending() -> bool:
                code, out = vm.run(f"cat {AGENT_STATE}")
                return code == 0 and '"pending": "2"' in out

            vm.wait_until(pending, UPDATE_TIMEOUT, "update to v2 pending", 0.3)
        # (leaving the with kills QEMU: a power loss)

        with system.boot(rootfs=image, snapshot=False) as vm:
            vm.wait_ready(UP_TIMEOUT)
            vm.open_shell()
            # The image is there at every moment: the old one or v2.
            sha = device_app_sha(vm)
            if sha not in (original, sha256(images["2"].image)):
                raise vm.fail("aember-stats's image is neither the old one nor v2")
            vm.wait_until(
                lambda: "update was interrupted (1), rolling back"
                in vm.run(f"cat {AGENT_LOG}")[1],
                UP_TIMEOUT,
                "the agent rolls the interrupted update back",
            )
            # Interrupted once: tried again, and this time it stays.
            wait_status(server, vm, "2", {"updated", "current"})
            if device_app_sha(vm) != sha256(images["2"].image):
                raise vm.fail("after the retry the image isn't v2")
            vm.wait_until(
                lambda: vm.states().get(APP) == "running", 60, f"{APP} running"
            )


@scenario(
    "fleet-install",
    "A device with no app containers is claimed; aember-stats is installed on "
    "it, is there after a power loss and is updated; one that exits at once is "
    "removed again by itself; aember-stats is removed",
)
def fleet_install(system: System) -> None:
    images = app_versions(system, {"1": True, "2": True, "3": False})
    only = {"allow_unsigned": True, "containers": []}
    for name in ("auth", "agent"):
        entry = json.loads((Path(system.input(name)) / "container.json").read_text())
        only["containers"].append(entry)
    fleet_connection = {c["name"] for c in only["containers"]}

    with FleetServer(system.input("server-image")) as server:
        image = device_image(
            system,
            server,
            system.name,
            {"/etc/aember/containers.json": json.dumps(only)},
            join=False,
        )

        def containers(vm: Vm) -> dict[str, str]:
            status = json.loads(vm.sh("cat /var/log/aember-status.json"))
            return {
                s["name"]: s["state"]
                for s in status["services"]
                if s["type"] == "container"
            }

        def until(vm: Vm, check, what: str, timeout: int = UPDATE_TIMEOUT):
            try:
                return vm.wait_until(check, timeout, what)
            except AssertionError as e:
                raise AssertionError(f"{e}\n{diagnostics(server, vm)}") from None

        def reported(name: str) -> dict | None:
            status = server.devices()[0].get("status") or {}
            return next(
                (s for s in status.get("services", []) if s["name"] == name), None
            )

        with system.boot(rootfs=image, snapshot=False) as vm:
            vm.wait_ready(UP_TIMEOUT)
            vm.open_shell()
            until(
                vm,
                lambda: containers(vm) == dict.fromkeys(fleet_connection, "running"),
                "only the fleet connection runs",
            )
            code = until(
                vm,
                lambda: (server.devices() or [{}])[0].get("claim_code"),
                "the device waits to be claimed",
            )
            server.admin("claim", code, "--group", GROUP)
            wait_enrolled(server, vm)

            server.upload(images["1"].package, APP, "1")
            server.assign(APP, "1")
            wait_status(server, vm, "1", {"updated", "current"})
            until(
                vm,
                lambda: "aember-stats v1" in running_app_version(vm)
                and containers(vm).get(APP) == "running",
                "aember-stats v1 runs",
                60,
            )
            service = until(vm, lambda: reported(APP), "it is reported", 60)
            if not service["added"]:
                raise vm.fail(f"not reported as added: {service}")
        # (QEMU killed: a power loss)

        with system.boot(rootfs=image, snapshot=False) as vm:
            vm.wait_ready(UP_TIMEOUT)
            vm.open_shell()
            until(
                vm,
                lambda: "aember-stats v1" in running_app_version(vm)
                and containers(vm).get(APP) == "running",
                "aember-stats runs again after the reboot",
            )
            # Updated like the image's own containers.
            server.upload(images["2"].package, APP, "2")
            server.assign(APP, "2")
            wait_status(server, vm, "2", {"updated", "current"})

            # Removed: stopped, deleted, gone from the status.
            def removed() -> bool:
                gone = vm.run(f"ls -d /var/lib/aember/{APP}*")[0] != 0
                return gone and APP not in containers(vm)

            server.admin("remove", APP, "--group", GROUP)
            until(vm, removed, "aember-stats removed")
            until(vm, lambda: reported(APP) is None, "the server knows", 60)

            # One that exits at once goes by itself, and isn't tried again.
            server.upload(images["3"].package, APP, "3")
            server.assign(APP, "3")

            def failed() -> bool:
                c = server.container_status(APP)
                return "3" in c.get("failed_versions", []) and not c.get("version")

            until(vm, failed, "v3 failed")
            until(vm, removed, "v3 is gone again", 30)
            if containers(vm) != dict.fromkeys(fleet_connection, "running"):
                raise vm.fail(f"left: {containers(vm)}")
            log = vm.sh(f"cat {AGENT_LOG}")
            if "3 didn't stay up: removing it again" not in log:
                raise vm.fail(f"no removal in the agent's log:\n{log}")


@scenario(
    "fleet-control",
    "aember-stats is stopped and the device restarted from the fleet: it stays "
    "stopped until it is started again; then the device is turned off",
)
def fleet_control(system: System) -> None:
    with FleetServer(system.input("server-image")) as server:
        image = device_image(system, server, system.name)

        def command(*args: str) -> None:
            server.admin("command", server.devices()[0]["id"], *args)

        def last() -> tuple[str, str]:
            c = server.devices()[0]["commands"][0]
            return c["action"], c["state"]

        def stats(vm: Vm) -> str | None:
            return vm.states().get(APP)

        def until(vm: Vm, check, what: str, timeout: int = 90) -> None:
            try:
                vm.wait_until(check, timeout, what)
            except AssertionError as e:
                raise AssertionError(f"{e}\n{diagnostics(server, vm)}") from None

        with system.boot(rootfs=image, snapshot=False) as vm:
            vm.wait_ready(UP_TIMEOUT)
            vm.open_shell()
            wait_enrolled(server, vm)
            until(vm, lambda: stats(vm) == "running", "aember-stats runs")
            command("restart", APP)
            until(vm, lambda: last() == ("restart", "done"), "restarted")
            command("stop", APP)
            until(vm, lambda: last() == ("stop", "done"), "stopped")
            until(vm, lambda: stats(vm) == "disabled", "it is disabled", 20)
            command("reboot")
            if (code := vm.wait_exit(120)) != 0:  # QEMU runs with -no-reboot
                raise vm.fail(f"QEMU exited {code}")
        if last() != ("reboot", "done"):
            raise AssertionError(f"the server wasn't told: {last()}")

        with system.boot(rootfs=image, snapshot=False) as vm:
            vm.wait_ready(UP_TIMEOUT)
            vm.open_shell()
            until(vm, lambda: stats(vm) == "disabled", "still disabled")
            command("start", APP)
            until(vm, lambda: last() == ("start", "done"), "started")
            until(vm, lambda: stats(vm) == "running", "aember-stats runs again", 30)
            command("poweroff")
            if (code := vm.wait_exit(120)) != 0:
                raise vm.fail(f"QEMU exited {code}")
        if last() != ("poweroff", "done"):
            raise AssertionError(f"the server wasn't told: {last()}")


# The name the system (aember's A/B update, an .aember-os image) is released
# and assigned under.
SYSTEM = "aember-os"


@scenario(
    "fleet-system-update",
    "A system image (aember's A/B slots) is assigned: the agent downloads "
    "it, aember-updated writes the other slot, the device reboots into it, "
    "commits it, and the agent reports the new version",
)
def fleet_system_update(system: System) -> None:
    if not is_ab_disk(system.rootfs):
        raise AssertionError(
            "aember's image has no A/B slots (etc/aember/update.json on the board)"
        )
    version = "9.9.9-fleet"
    with FleetServer(system.input("server-image")) as server:
        # Its own disk, booted twice (the reboot ends QEMU: -no-reboot).
        public = aember_package.public_key_text(ed25519.public_key(TEST_KEY_SEED))
        disk = device_image(
            system, server, system.name, {"/etc/aember/keys/systemtest.pub": public}
        )
        # The new system is this device's slot a (with auth and the agent
        # set up) as another version, like a board's next release.
        update = derived_system_image(system, system.name, version, source_disk=disk)
        server.upload(update, SYSTEM, version)
        with system.boot(rootfs=disk, snapshot=False) as vm:
            boot_up(system, vm)
            wait_enrolled(server, vm)
            server.assign(SYSTEM, version)
            try:
                vm.wait_for(
                    r"reboot: Restarting system",
                    UPDATE_TIMEOUT,
                    what="the agent's reboot into the new system",
                )
            except AssertionError as e:
                raise AssertionError(f"{e}\n{diagnostics(server, vm)}") from None
            vm.wait_exit(60)
        with system.boot(rootfs=disk, snapshot=False) as vm:
            vm.wait_for(
                rf"A/B: booting slot b \({version}\), trial",
                60,
                what="the trial boot of the new system",
            )
            boot_up(system, vm)

            def current() -> dict | None:
                s = server.system_status()
                ok = s.get("state") == "current" and s.get("running") == version
                return s if ok else None

            try:
                vm.wait_until(current, UPDATE_TIMEOUT, f"system {version} current")
            except AssertionError as e:
                raise AssertionError(f"{e}\n{diagnostics(server, vm)}") from None
            status = json.loads(vm.sh("aember-updated status"))
            if status.get("primary") != "b" or status.get("trial"):
                raise vm.fail(f"slot b isn't committed: {status}")
            # The device kept its identity and its containers.
            if vm.run(f"test -s {AUTH_DEVICE}")[0] != 0:
                raise vm.fail(f"no {AUTH_DEVICE} on the new system")
