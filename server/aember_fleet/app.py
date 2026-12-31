"""The HTTP API (FastAPI).

Devices (aember-auth on the device does enroll and login; the aember-fleet
agent reaches the device endpoints through aember-auth's socket):

    POST /api/v1/enroll                 {join_token, public_key, name, info}
    POST /api/v1/auth/challenge         {device_id}            -> {nonce}
    POST /api/v1/auth/token             {device_id, nonce, signature}
    GET  /api/v1/device/desired?arch=T  what to run (signed manifests); T is
                                        the device's aember target
    GET  /api/v1/device/artifacts/<id>  an assigned artifact's image
    POST /api/v1/device/status          what runs, and how it went

Admin (Authorization: Bearer <data/admin.token>):

    POST /api/v1/admin/join-tokens      {group, uses, ttl_hours}
    GET  /api/v1/admin/devices
    PUT  /api/v1/admin/devices/<id>/group  {group}
    PUT  /api/v1/admin/artifacts        image body; X-Aember-Manifest
                                        (base64), X-Aember-Signature
    GET  /api/v1/admin/artifacts
    POST /api/v1/admin/assign           {container, version, group | device}
    POST /api/v1/admin/unassign         {container, group | device}
    POST /api/v1/admin/remove           {container, group | device}: take an
                                        added container off the device(s)
    POST /api/v1/admin/command          {device, action, container}: reboot or
                                        poweroff, or start/stop/restart one
                                        container; once, at the next check-in
    GET  /api/v1/admin/commands         the last ones: who, what, when, result
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import tempfile
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import security
from .store import REMOVED, Store

TOKEN_TTL = 900  # s: device access tokens
ADMIN_TTL = 12 * 3600  # s: admin sessions (`aember-fleet login`)
UNCLAIMED_TTL = 7 * 24 * 3600  # s: an unclaimed device is forgotten after
CLAIM_FAILURES = 10  # wrong claim codes per minute before 429
DEFAULT_USER = ("admin", "admin")  # created on first start; must be changed
# $AEMBER_FLEET_ADMIN_PASSWORD (8+ characters) on the first start: the
# admin's password instead, nothing to change (deployment scripts).
ADMIN_PASSWORD_ENV = "AEMBER_FLEET_ADMIN_PASSWORD"
LOGIN_WINDOW = 15 * 60  # failed logins counted over this many seconds
LOGIN_FAILURES_PER_USER = 5  # then 429 for that user name
LOGIN_FAILURES_PER_IP = 20  # then 429 for that address
ROLES = ("admin", "viewer")  # viewer: sees everything, changes nothing
ARCH_RE = re.compile(r"[a-z0-9_]+(-[a-z0-9_]+)*")
# s: how often agents ask (AEMBER_FLEET_POLL_INTERVAL; tests use less)
POLL_INTERVAL = int(os.environ.get("AEMBER_FLEET_POLL_INTERVAL", "60"))
# Releases and assignments of this name are system images (.aember-os,
# aember's doc/system-updates.md), not a container.
SYSTEM = "aember-os"
# A device without them is lost to the fleet: never removed.
FLEET_CONNECTION = ("aember-auth", "aember-fleet-agent")
COMMAND_TTL = 15 * 60  # s: a command the device didn't fetch by then is void


class DataDir:
    """Everything the server keeps: data/fleet.db, data/token.secret,
    data/admin.token, data/release.pub, data/artifacts/."""

    def __init__(self, path: Path, admin_password: str | None = None):
        self.path = Path(path)
        self.artifacts = self.path / "artifacts"
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.path / "fleet.db")
        self.token_secret = self._read_or_create("token.secret")
        self.admin_token = self._read_or_create("admin.token")
        if not self.store.has_users():
            name, password = DEFAULT_USER
            chosen = admin_password or os.environ.get(ADMIN_PASSWORD_ENV, "")
            if len(chosen) >= 8:
                self.store.add_user(
                    name, security.hash_password(chosen), "admin", False
                )
            else:
                self.store.add_user(
                    name, security.hash_password(password), "admin", True
                )
        else:
            # Servers from before: an admin still on "admin" must change it.
            u = self.store.user(DEFAULT_USER[0])
            if (
                u is not None
                and not u["must_change"]
                and security.check_password(u["password"], DEFAULT_USER[1])
            ):
                self.store.set_password(u["name"], u["password"], True)
        release_pub = self.path / "release.pub"
        if not release_pub.is_file():
            raise FileNotFoundError(
                f"{release_pub}: the release public key (`aember-fleet init`)"
            )
        self.release_pub = release_pub.read_text().strip()
        security.public_key_from_b64(self.release_pub)  # valid?

    def _read_or_create(self, name: str) -> str:
        p = self.path / name
        if not p.is_file():
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(security.new_secret() + "\n")
        return p.read_text().strip()


# --- request bodies -----------------------------------------------------------


class Enroll(BaseModel):
    join_token: str = ""  # none: the device waits to be claimed
    public_key: str
    name: str = Field(min_length=1, max_length=64)
    info: dict = {}


class Challenge(BaseModel):
    device_id: str


class TokenRequest(BaseModel):
    device_id: str
    nonce: str
    signature: str


class Service(BaseModel):
    """One program or container on the device, from PID 1's status."""

    name: str = Field(min_length=1, max_length=128)
    type: str = Field(pattern=r"^(process|container)$")
    state: str = Field(max_length=128)
    # A container added to the device, not the image's: it can be removed.
    added: bool = False


class CommandResult(BaseModel):
    id: str = Field(max_length=64)
    error: str = Field("", max_length=1024)  # "": done


class Status(BaseModel):
    containers: list[dict] = []  # what the fleet assigned, and how it went
    # Everything that runs (None: an older agent that doesn't report it).
    services: list[Service] | None = Field(None, max_length=256)
    system: dict | None = None
    commands: list[CommandResult] = Field([], max_length=256)


class CommandRequest(BaseModel):
    device: str
    action: str = Field(pattern=r"^(reboot|poweroff|start|stop|restart)$")
    container: str = Field("", max_length=128)


class JoinTokenRequest(BaseModel):
    group: str = "default"
    uses: int = Field(1, ge=1)
    ttl_hours: float = Field(24, gt=0)


class Login(BaseModel):
    user: str = Field(min_length=1)
    password: str


class Password(BaseModel):
    password: str = Field(min_length=8, max_length=256)


class NewUser(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,31}$")
    password: str = Field(min_length=8, max_length=256)
    role: str = Field(pattern=r"^(admin|viewer)$")


class Claim(BaseModel):
    code: str = Field(min_length=8, max_length=16)
    group: str = Field("default", min_length=1)


class GroupRequest(BaseModel):
    group: str = Field(min_length=1)


class Assign(BaseModel):
    container: str = Field(min_length=1)
    version: str | None = None
    group: str | None = None
    device: str | None = None
    # assign: several devices at once, all or none.
    devices: list[str] | None = Field(None, min_length=1, max_length=1000)


# --- the app -------------------------------------------------------------------


def finite(value):
    """@p value if it is valid JSON. Python's json reads NaN and Infinity, but
    the responses can't carry them: one device's report with a NaN made the
    admin's device list fail for good."""
    try:
        json.dumps(value, allow_nan=False)
    except ValueError:
        raise HTTPException(422, "NaN and Infinity are not JSON")
    return value


def create_app(data_path: Path) -> FastAPI:
    data = DataDir(data_path)
    store = data.store
    app = FastAPI(title="aember-fleet", version="0.2.0")
    app.state.data = data

    def bearer(authorization: str | None) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer token")
        return authorization.removeprefix("Bearer ").strip()

    def device_auth(authorization: str | None = Header(None)):
        device_id = security.check_token(data.token_secret, bearer(authorization))
        device = store.device(device_id) if device_id else None
        if device is None:
            raise HTTPException(401, "invalid or expired token")
        return device

    def session(authorization: str | None = Header(None)) -> dict:
        """Who calls: the admin token (data/admin.token: scripts) or a
        user's session (`aember-fleet login`, the web page). A session names
        the user and its password's generation: a new password ends it."""
        token = bearer(authorization)
        if hmac.compare_digest(token, data.admin_token):
            return {"name": "admin-token", "role": "admin", "must_change": False}
        subject = security.check_token(data.token_secret, token) or ""
        kind, _, rest = subject.partition(":")
        name, _, generation = rest.rpartition(":")
        u = store.user(name) if kind == "user" and name else None
        if u is None or str(u["generation"]) != generation:
            raise HTTPException(
                401, "log in (aember-fleet login) or use the admin token"
            )
        return {"name": name, "role": u["role"], "must_change": bool(u["must_change"])}

    def viewer_user(who: dict = Depends(session)) -> dict:
        if who["must_change"]:
            raise HTTPException(
                403, "change the default password first (aember-fleet passwd)"
            )
        return who

    def admin_user(who: dict = Depends(viewer_user)) -> str:
        if who["role"] != "admin":
            raise HTTPException(403, "this needs an admin (you are a viewer)")
        return who["name"]

    def admin_auth(user: str = Depends(admin_user)) -> None:
        pass

    def viewer_auth(who: dict = Depends(viewer_user)) -> None:
        pass

    login_failures: dict[str, list[float]] = {}

    def login_blocked(keys: list[str], now: float) -> bool:
        for key in keys:
            recent = [t for t in login_failures.get(key, []) if t > now - LOGIN_WINDOW]
            login_failures[key] = recent
            limit = (
                LOGIN_FAILURES_PER_IP
                if key.startswith("ip:")
                else LOGIN_FAILURES_PER_USER
            )
            if len(recent) >= limit:
                return True
        return False

    claim_failures: list[float] = []

    def target(body) -> tuple[str, str]:
        if (body.group is None) == (body.device is None):
            raise HTTPException(422, "give a group or a device")
        if body.device is not None and store.device(body.device) is None:
            raise HTTPException(404, f"no device {body.device}")
        return ("group", body.group) if body.group else ("device", body.device)

    # --- the admin web page (web/: static, the API does the rest) ----------

    web = Path(__file__).parent / "web"
    web_types = {
        "index.html": "text/html",
        "app.js": "text/javascript",
        "app.css": "text/css",
    }
    web_headers = {
        # Only its own script and style; no inline code, no framing.
        "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-cache",
    }

    @app.get("/", include_in_schema=False)
    def web_index():
        return FileResponse(
            web / "index.html", media_type="text/html", headers=web_headers
        )

    @app.get("/web/{name}", include_in_schema=False)
    def web_file(name: str):
        if name not in web_types:
            raise HTTPException(404, "not found")
        return FileResponse(web / name, media_type=web_types[name], headers=web_headers)

    @app.get("/api/v1/health")
    def health():
        return {"ok": True}

    # --- device: enrollment and login --------------------------------------

    @app.post("/api/v1/enroll")
    def enroll(body: Enroll):
        try:
            security.public_key_from_b64(body.public_key)
        except ValueError:
            raise HTTPException(422, "public_key: base64 of 32 bytes")
        info = finite(body.info)  # before the join token is used up
        existing = store.device_by_key(body.public_key)
        if existing is not None:  # the same device again (lost its state file)
            return {"device_id": existing["id"]}
        arch = str(info.get("arch", "unknown"))
        if not body.join_token:  # waits until an admin claims its code
            store.purge_unclaimed(UNCLAIMED_TTL)
            device_id = store.add_device(
                body.name, body.public_key, "", arch, info, claimed=False
            )
            return {"device_id": device_id, "claimed": False}
        group = store.use_join_token(body.join_token)
        if group is None:
            raise HTTPException(403, "invalid, used up or expired join token")
        device_id = store.add_device(body.name, body.public_key, group, arch, info)
        return {"device_id": device_id}

    @app.post("/api/v1/auth/challenge")
    def challenge(body: Challenge):
        if store.device(body.device_id) is None:
            raise HTTPException(404, "unknown device")
        nonce = security.new_secret(24)
        store.add_challenge(nonce, body.device_id)
        return {"nonce": nonce}

    @app.post("/api/v1/auth/token")
    def token(body: TokenRequest):
        device = store.device(body.device_id)
        if device is None or not store.take_challenge(body.nonce, body.device_id):
            raise HTTPException(401, "unknown device or challenge")
        message = security.challenge_message(body.device_id, body.nonce)
        if not security.verify(device["public_key"], message, body.signature):
            raise HTTPException(401, "bad signature")
        store.seen(body.device_id)
        if not device["claimed"]:
            raise HTTPException(403, "unclaimed")
        return {
            "token": security.make_token(data.token_secret, body.device_id, TOKEN_TTL),
            "expires_in": TOKEN_TTL,
        }

    # --- device: desired state, artifacts, status --------------------------

    def desired_entries(device) -> list[dict]:
        entries = []
        for container, version in sorted(store.desired(device).items()):
            art = store.find_artifact(container, version, device["arch"])
            if art is None:
                continue  # no build for this architecture: nothing to do
            entries.append(
                {
                    "name": container,
                    "version": version,
                    "artifact": art["id"],
                    "manifest": art["manifest"],
                    "signature": art["signature"],
                }
            )
        return entries

    @app.get("/api/v1/device/desired")
    def desired(arch: str | None = None, device=Depends(device_auth)):
        # The agent knows the device's aember target (x64-poky-linux, its
        # -musl variant, ...), aember-auth only the CPU: releases are per
        # target, so the agent's word counts.
        if arch is not None:
            if not ARCH_RE.fullmatch(arch):
                raise HTTPException(422, "arch: an aember target like x64-poky-linux")
            if arch != device["arch"]:
                store.set_device_arch(device["id"], arch)
                device = store.device(device["id"])
        store.seen(device["id"])
        # The system (aember's A/B update, an .aember-os image) is released
        # and assigned like a container named SYSTEM; the agent gets it apart.
        entries = desired_entries(device)
        system = next((e for e in entries if e["name"] == SYSTEM), None)
        return {
            "poll_interval": POLL_INTERVAL,
            "containers": [e for e in entries if e["name"] != SYSTEM],
            "system": system,
            "remove": sorted(
                c for c, v in store.desired(device).items() if v == REMOVED
            ),
            "commands": [
                {k: c[k] for k in ("id", "action", "container")}
                for c in store.waiting_commands(device["id"])
            ],
        }

    @app.get("/api/v1/device/artifacts/{artifact_id}")
    def artifact(artifact_id: str, device=Depends(device_auth)):
        if artifact_id not in {e["artifact"] for e in desired_entries(device)}:
            raise HTTPException(404, "not an artifact of this device")
        path = data.artifacts / f"{artifact_id}.squashfs"
        return FileResponse(path, media_type="application/octet-stream")

    @app.post("/api/v1/device/status")
    def status(body: Status, device=Depends(device_auth)):
        for c in body.commands:
            store.finish_command(c.id, device["id"], c.error)
        store.report(
            device["id"],
            finite(body.model_dump(exclude_none=True, exclude={"commands"})),
        )
        return {"ok": True}

    # --- admin ---------------------------------------------------------------

    @app.post("/api/v1/admin/join-tokens", dependencies=[Depends(admin_auth)])
    def join_token(body: JoinTokenRequest):
        token = security.new_secret(18)
        store.add_join_token(token, body.group, body.uses, body.ttl_hours * 3600)
        return {"token": token, "group": body.group, "uses": body.uses}

    @app.post("/api/v1/admin/login")
    def login(body: Login, request: Request):
        now = time.time()
        ip = request.client.host if request.client else "?"
        keys = [f"user:{body.user}", f"ip:{ip}"]
        # Counted before the password is checked: no guessing past the limit.
        if login_blocked(keys, now):
            raise HTTPException(
                429, "too many failed logins; wait 15 minutes and try again"
            )
        u = store.user(body.user)
        if u is None or not security.check_password(u["password"], body.password):
            for key in keys:
                login_failures.setdefault(key, []).append(now)
            raise HTTPException(401, "wrong user or password")
        login_failures.pop(keys[0], None)
        return {
            "token": security.make_token(
                data.token_secret, f"user:{u['name']}:{u['generation']}", ADMIN_TTL
            ),
            "expires_in": ADMIN_TTL,
            "role": u["role"],
            "must_change": bool(u["must_change"]),
            "default_password": bool(u["must_change"]),  # older clients
        }

    @app.put("/api/v1/admin/password")
    def set_password(body: Password, who: dict = Depends(session)):
        if who["name"] == "admin-token":
            raise HTTPException(422, "log in as a user to change its password")
        u = store.user(who["name"])
        if security.check_password(u["password"], body.password):
            raise HTTPException(422, "choose a new password")
        store.set_password(who["name"], security.hash_password(body.password), False)
        # This session ended with the old password: a new one.
        return {
            "ok": True,
            "token": security.make_token(
                data.token_secret,
                f"user:{who['name']}:{u['generation'] + 1}",
                ADMIN_TTL,
            ),
        }

    @app.get("/api/v1/admin/users", dependencies=[Depends(admin_auth)])
    def users():
        return {
            "users": [
                {
                    "name": u["name"],
                    "role": u["role"],
                    "must_change": bool(u["must_change"]),
                }
                for u in store.users()
            ]
        }

    @app.post("/api/v1/admin/users", dependencies=[Depends(admin_auth)])
    def add_user(body: NewUser):
        # A first password the person changes when they log in.
        if not store.add_user(
            body.name, security.hash_password(body.password), body.role, True
        ):
            raise HTTPException(409, f"{body.name} exists")
        return {"ok": True}

    @app.put("/api/v1/admin/users/{name}/password")
    def reset_password(name: str, body: Password, me: str = Depends(admin_user)):
        if store.user(name) is None:
            raise HTTPException(404, f"no user {name}")
        # Forgotten password: an admin sets a temporary one, to be changed.
        store.set_password(name, security.hash_password(body.password), name != me)
        return {"ok": True}

    @app.delete("/api/v1/admin/users/{name}")
    def remove_user(name: str, me: str = Depends(admin_user)):
        u = store.user(name)
        if u is None:
            raise HTTPException(404, f"no user {name}")
        if name == me:
            raise HTTPException(422, "you can't remove yourself")
        if u["role"] == "admin" and store.admins() <= 1:
            raise HTTPException(422, "the last admin stays")
        store.remove_user(name)
        return {"ok": True}

    @app.post("/api/v1/admin/claim", dependencies=[Depends(admin_auth)])
    def claim(body: Claim):
        now = time.time()
        claim_failures[:] = [t for t in claim_failures if t > now - 60]
        if len(claim_failures) >= CLAIM_FAILURES:
            raise HTTPException(429, "too many wrong claim codes; wait a minute")
        code = security.normalize_claim_code(body.code)
        store.purge_unclaimed(UNCLAIMED_TTL)
        for d in store.unclaimed():
            if hmac.compare_digest(security.claim_code(d["public_key"]), code):
                store.claim(d["id"], body.group)
                return device_view(store.device(d["id"]))
        claim_failures.append(now)
        raise HTTPException(404, f"no unclaimed device with code {code}")

    def command_view(c) -> dict:
        state = "waiting"
        if c["finished"] is not None:
            state = "failed" if c["error"] else "done"
        elif c["expires"] <= time.time():
            state = "expired"
        keys = "id device_id action container created created_by finished error"
        return {**{k: c[k] for k in keys.split()}, "state": state}

    def device_view(row) -> dict:
        claimed = bool(row["claimed"])
        wanted = store.desired(row)
        return {
            "id": row["id"],
            "name": row["name"],
            "claimed": claimed,
            **(
                {}
                if claimed
                else {"claim_code": security.claim_code(row["public_key"])}
            ),
            "group": row["grp"],
            "arch": row["arch"],
            "enrolled": row["enrolled"],
            "last_seen": row["last_seen"],
            "status": json.loads(row["status"]) if row["status"] else None,
            "desired": {c: v for c, v in wanted.items() if v != REMOVED},
            "remove": sorted(c for c, v in wanted.items() if v == REMOVED),
            "commands": [command_view(c) for c in store.commands(5, row["id"])],
        }

    @app.get("/api/v1/admin/devices", dependencies=[Depends(viewer_auth)])
    def devices():
        return {"devices": [device_view(d) for d in store.devices()]}

    @app.put(
        "/api/v1/admin/devices/{device_id}/group", dependencies=[Depends(admin_auth)]
    )
    def set_group(device_id: str, body: GroupRequest):
        if not store.set_device_group(device_id, body.group):
            raise HTTPException(404, f"no device {device_id}")
        return {"ok": True}

    @app.put("/api/v1/admin/artifacts", dependencies=[Depends(admin_auth)])
    async def upload(
        request: Request,
        x_aember_manifest: str = Header(...),
        x_aember_signature: str = Header(...),
    ):
        try:
            manifest = security.unb64(x_aember_manifest).decode()
            fields = json.loads(manifest)
            container, version, arch = (
                fields["container"],
                fields["version"],
                fields["arch"],
            )
            sha256, size = fields["sha256"], int(fields["size"])
        except (ValueError, KeyError, TypeError, OverflowError):  # int(1e400)
            raise HTTPException(422, "X-Aember-Manifest: base64 of a release manifest")
        if manifest != security.canonical_manifest(
            container, version, arch, sha256, size
        ):
            raise HTTPException(422, "manifest is not in canonical form")
        if not security.verify(data.release_pub, manifest.encode(), x_aember_signature):
            raise HTTPException(403, "release signature doesn't verify")
        if store.find_artifact(container, version, arch) is not None:
            raise HTTPException(409, f"{container} {version} {arch} exists already")

        fd, tmp = tempfile.mkstemp(dir=data.artifacts, suffix=".part")
        got = 0
        h = hashlib.sha256()
        with os.fdopen(fd, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
        if got != size or h.hexdigest() != sha256:
            os.unlink(tmp)
            raise HTTPException(422, "upload doesn't match the manifest's size/sha256")
        artifact_id = store.add_artifact(
            container, version, arch, sha256, size, manifest, x_aember_signature
        )
        os.replace(tmp, data.artifacts / f"{artifact_id}.squashfs")
        return {"artifact": artifact_id}

    @app.get("/api/v1/admin/artifacts", dependencies=[Depends(viewer_auth)])
    def artifacts():
        return {
            "artifacts": [
                {
                    k: a[k]
                    for k in ("id", "container", "version", "arch", "size", "created")
                }
                for a in store.artifacts()
            ]
        }

    @app.post("/api/v1/admin/assign", dependencies=[Depends(admin_auth)])
    def assign(body: Assign):
        if not body.version:
            raise HTTPException(422, "version is missing")
        if not any(
            a["container"] == body.container and a["version"] == body.version
            for a in store.artifacts()
        ):
            raise HTTPException(404, f"no artifact {body.container} {body.version}")
        if body.devices is not None:
            if body.group is not None or body.device is not None:
                raise HTTPException(422, "give a group, a device or devices")
            for d in body.devices:
                if store.device(d) is None:
                    raise HTTPException(404, f"no device {d}")
            for d in body.devices:
                store.assign("device", d, body.container, body.version)
            return {"ok": True}
        kind, tgt = target(body)
        store.assign(kind, tgt, body.container, body.version)
        return {"ok": True}

    @app.post("/api/v1/admin/remove", dependencies=[Depends(admin_auth)])
    def remove(body: Assign):
        if body.container == SYSTEM or body.container in FLEET_CONNECTION:
            raise HTTPException(422, f"{body.container} can't be removed")
        kind, tgt = target(body)
        store.assign(kind, tgt, body.container, REMOVED)
        return {"ok": True}

    @app.post("/api/v1/admin/command")
    def command(body: CommandRequest, me: str = Depends(admin_user)):
        device = store.device(body.device)
        if device is None or not device["claimed"]:
            raise HTTPException(404, f"no claimed device {body.device}")
        whole_device = body.action in ("reboot", "poweroff")
        if whole_device == bool(body.container):
            raise HTTPException(
                422, "a container for start, stop and restart; none for the device"
            )
        if body.container in FLEET_CONNECTION:
            raise HTTPException(
                422, f"{body.container} keeps the device in the fleet: hands off"
            )
        command_id = store.add_command(
            body.device, body.action, body.container, me, COMMAND_TTL
        )
        return {"ok": True, "id": command_id}

    @app.get("/api/v1/admin/commands", dependencies=[Depends(viewer_auth)])
    def commands():
        return {"commands": [command_view(c) for c in store.commands(100)]}

    @app.get("/api/v1/admin/assignments", dependencies=[Depends(viewer_auth)])
    def assignments():
        return {
            "assignments": [
                {
                    "kind": a["target_kind"],
                    "target": a["target"],
                    "container": a["container"],
                    "version": a["version"],
                }
                for a in store.assignments()
            ]
        }

    @app.post("/api/v1/admin/unassign", dependencies=[Depends(admin_auth)])
    def unassign(body: Assign):
        kind, tgt = target(body)
        if not store.unassign(kind, tgt, body.container):
            raise HTTPException(404, "no such assignment")
        return {"ok": True}

    return app


def app_from_env() -> FastAPI:
    """For uvicorn: AEMBER_FLEET_DATA (default /data)."""
    return create_app(Path(os.environ.get("AEMBER_FLEET_DATA", "/data")))
