"""`aember-fleet`: set up and run the server, and manage the fleet.

    aember-fleet init --data DIR --name fleet.example [--ip 10.0.2.2]
                      [--release-key FILE]
    aember-fleet serve --data DIR [--port 8443]
    aember-fleet login [--user admin]        (password asked; default admin/admin)
    aember-fleet passwd                      (the logged-in user's password)
    aember-fleet claim CODE [--group G]      (a device's claim code, XXXX-XXXX)
    aember-fleet join-token [--group G] [--uses N] [--ttl-hours H]
    aember-fleet devices
    aember-fleet group DEVICE GROUP
    aember-fleet upload IMAGE --container NAME --version V --arch ARCH
                        --release-key FILE
    aember-fleet artifacts
    aember-fleet assign CONTAINER VERSION (--group G | --device ID)
    aember-fleet unassign CONTAINER (--group G | --device ID)
    aember-fleet remove CONTAINER (--group G | --device ID)
    aember-fleet command DEVICE reboot|poweroff
    aember-fleet command DEVICE start|stop|restart CONTAINER
    aember-fleet commands               the last ones and how they went

Admin commands talk to --server (default https://localhost:8443) with the
session of `login` (~/.config/aember-fleet/session.json), else the admin
token from --data (or --token), and the CA from --data (or --ca).
"""

from __future__ import annotations

import argparse
import datetime
import getpass
import ipaddress
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

from . import security


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def init(
    data: Path,
    name: str,
    ips: list[str],
    release_key: Path,
    admin_password: str | None = None,
) -> None:
    """TLS CA + server certificate, release key pair, admin token, the user
    admin (@p admin_password, or admin/admin to be changed at first login)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    tls = data / "tls"
    if (tls / "ca.crt").exists():
        raise SystemExit(f"{data} is set up already")
    now = datetime.datetime.now(datetime.timezone.utc)

    def pem_key(key) -> bytes:
        return key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "aember-fleet CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    srv_key = ec.generate_private_key(ec.SECP256R1())
    sans: list[x509.GeneralName] = [x509.DNSName(name)]
    sans += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips]
    srv = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_private(tls / "ca.key", pem_key(ca_key))
    (tls / "ca.crt").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    _write_private(tls / "server.key", pem_key(srv_key))
    (tls / "server.crt").write_bytes(
        srv.public_bytes(serialization.Encoding.PEM)
        + ca.public_bytes(serialization.Encoding.PEM)
    )

    seed, pub = security.generate_release_key()
    if release_key.exists():
        raise SystemExit(f"{release_key} exists already")
    _write_private(release_key, security.b64(seed).encode() + b"\n")
    (data / "release.pub").write_text(pub + "\n")

    from .app import DataDir

    if admin_password is not None and len(admin_password) < 8:
        raise SystemExit("--admin-password: at least 8 characters")
    # Creates fleet.db, token.secret, admin.token and the admin.
    DataDir(data, admin_password)
    print(f"fleet data:        {data}")
    print(f"server name:       {name} {' '.join(ips)}")
    print(
        f"devices' CA:       {tls / 'ca.crt'}  (into the board's /etc/aember/auth/ca.pem)"
    )
    print(f"release public key {pub}  (into the board's /etc/aember/fleet/fleet.json)")
    print(f"release key:       {release_key}  (keep it off the server)")
    print(f"admin token:       {data / 'admin.token'}")


def serve(data: Path, port: int, host: str, trusted_proxy: str | None = None) -> None:
    import uvicorn

    os.environ["AEMBER_FLEET_DATA"] = str(data)
    uvicorn.run(
        "aember_fleet.app:app_from_env",
        factory=True,
        host=host,
        port=port,
        ssl_certfile=str(data / "tls" / "server.crt"),
        ssl_keyfile=str(data / "tls" / "server.key"),
        # Behind a reverse proxy (deploy/: Caddy for the web page): the
        # visitor's address from X-Forwarded-For, but only from that proxy
        # (devices connect directly; they can't fake their address).
        proxy_headers=trusted_proxy is not None,
        forwarded_allow_ips=trusted_proxy or "",
    )


class Admin:
    def __init__(self, server: str, token: str, ca: str | None):
        self.server = server.rstrip("/")
        self.token = token
        self.ctx = ssl.create_default_context(cafile=ca) if ca else None

    def call(
        self,
        method: str,
        path: str,
        body=None,
        raw: bytes | None = None,
        headers: dict | None = None,
    ):
        data = (
            raw
            if raw is not None
            else (json.dumps(body).encode() if body is not None else None)
        )
        req = urllib.request.Request(self.server + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        if raw is None and body is not None:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, context=self.ctx) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            raise SystemExit(f"{method} {path}: {e.code} {detail}") from None
        except urllib.error.URLError as e:
            raise SystemExit(f"cannot reach {self.server}: {e.reason}") from None


def session_file() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "aember-fleet" / "session.json"


def read_session(server: str) -> str | None:
    """The token `login` saved for @p server, if any."""
    try:
        s = json.loads(session_file().read_text())
    except (OSError, ValueError):
        return None
    if isinstance(s, dict) and s.get("server") == server.rstrip("/"):
        token = s.get("token")
        return token if isinstance(token, str) else None
    return None


def login(server: str, ca: str | None, user: str, password: str) -> dict:
    out = Admin(server, "", ca).call(
        "POST", "/api/v1/admin/login", {"user": user, "password": password}
    )
    _write_private(
        session_file(),
        json.dumps(
            {"server": server.rstrip("/"), "user": user, "token": out["token"]}
        ).encode(),
    )
    return out


def upload(
    admin: Admin,
    image: Path,
    container: str,
    version: str,
    arch: str,
    release_key: Path,
) -> dict:
    seed = security.unb64(release_key.read_text().strip())
    key = security.release_key_from_seed(seed)
    sha = security.sha256_file(image)
    manifest = security.canonical_manifest(
        container, version, arch, sha, image.stat().st_size
    )
    return admin.call(
        "PUT",
        "/api/v1/admin/artifacts",
        raw=image.read_bytes(),
        headers={
            "X-Aember-Manifest": security.b64(manifest.encode()),
            "X-Aember-Signature": security.sign_manifest(key, manifest),
            "Content-Type": "application/octet-stream",
        },
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="aember-fleet",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--data", type=Path, default=Path(os.environ.get("AEMBER_FLEET_DATA", "data"))
    )
    ap.add_argument(
        "--server",
        default=os.environ.get("AEMBER_FLEET_SERVER", "https://localhost:8443"),
    )
    ap.add_argument("--token", help="admin token (default: DATA/admin.token)")
    ap.add_argument("--ca", help="CA certificate (default: DATA/tls/ca.crt)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init")
    p.add_argument("--name", required=True, help="the server's DNS name (certificate)")
    p.add_argument("--ip", action="append", default=[], help="also valid for this IP")
    p.add_argument("--release-key", type=Path, default=Path("release.key"))
    p.add_argument(
        "--admin-password",
        default=os.environ.get("AEMBER_FLEET_ADMIN_PASSWORD"),
        help="the admin's password (default: admin, changed at first login)",
    )
    p = sub.add_parser("serve")
    p.add_argument("--port", type=int, default=8443)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument(
        "--trusted-proxy",
        default=os.environ.get("AEMBER_FLEET_TRUSTED_PROXY"),
        help="the reverse proxy's address: its X-Forwarded-For is believed",
    )
    p = sub.add_parser("login")
    p.add_argument("--user", default="admin")
    p.add_argument("--password", help="default: asked (AEMBER_FLEET_PASSWORD)")
    sub.add_parser("passwd")
    sub.add_parser("users")
    p = sub.add_parser("user-add")
    p.add_argument("name")
    p.add_argument("--role", choices=("admin", "viewer"), default="viewer")
    p.add_argument("--password", help="the first password (default: asked)")
    p = sub.add_parser("user-remove")
    p.add_argument("name")
    p = sub.add_parser("user-reset", help="a temporary password, changed at login")
    p.add_argument("name")
    p.add_argument("--password", help="default: asked")
    p = sub.add_parser("claim")
    p.add_argument("code", help="the code the device shows, e.g. K7QF-29XM")
    p.add_argument("--group", default="default")
    p = sub.add_parser("join-token")
    p.add_argument("--group", default="default")
    p.add_argument("--uses", type=int, default=1)
    p.add_argument("--ttl-hours", type=float, default=24)
    sub.add_parser("devices")
    p = sub.add_parser("group")
    p.add_argument("device")
    p.add_argument("group")
    p = sub.add_parser("upload")
    p.add_argument("image", type=Path)
    p.add_argument("--container", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--arch", required=True)
    p.add_argument("--release-key", type=Path, required=True)
    sub.add_parser("artifacts")
    sub.add_parser("commands")
    p = sub.add_parser("command")
    p.add_argument("device")
    p.add_argument("action", choices=("reboot", "poweroff", "start", "stop", "restart"))
    p.add_argument("container", nargs="?", default="")
    for name in ("assign", "unassign", "remove"):
        p = sub.add_parser(name)
        p.add_argument("container")
        if name == "assign":
            p.add_argument("version")
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--group")
        g.add_argument("--device")
    a = ap.parse_args(argv)

    if a.cmd == "init":
        init(a.data, a.name, a.ip, a.release_key, a.admin_password)
        return 0
    if a.cmd == "serve":
        serve(a.data, a.port, a.host, a.trusted_proxy)
        return 0
    ca = a.ca or (
        str(a.data / "tls" / "ca.crt") if (a.data / "tls" / "ca.crt").exists() else None
    )
    if a.cmd == "login":
        password = (
            a.password
            or os.environ.get("AEMBER_FLEET_PASSWORD")
            or getpass.getpass(f"{a.user}@{a.server} password: ")
        )
        out = login(a.server, ca, a.user, password)
        print(f"Logged in as {a.user} ({out['expires_in'] // 3600} h).")
        if out.get("must_change"):
            print("Change this password before anything else: `aember-fleet passwd`.")
        return 0
    token = a.token or read_session(a.server)
    if token is None:
        token_file = a.data / "admin.token"
        if not token_file.is_file():
            raise SystemExit("not logged in: aember-fleet login")
        token = token_file.read_text().strip()
    admin = Admin(a.server, token, ca)

    def new_password(prompt: str = "new password: ") -> str:
        new = getpass.getpass(prompt)
        if new != getpass.getpass("again: "):
            raise SystemExit("the passwords differ")
        return new

    if a.cmd == "passwd":
        new = new_password()
        out = admin.call("PUT", "/api/v1/admin/password", {"password": new})
        # The old session ended with the old password: keep the new one.
        s = json.loads(session_file().read_text()) if session_file().is_file() else {}
        if out.get("token") and s.get("server") == a.server.rstrip("/"):
            s["token"] = out.pop("token")
            _write_private(session_file(), json.dumps(s).encode())
        out.pop("token", None)
    elif a.cmd == "users":
        out = admin.call("GET", "/api/v1/admin/users")
    elif a.cmd == "user-add":
        out = admin.call(
            "POST",
            "/api/v1/admin/users",
            {
                "name": a.name,
                "role": a.role,
                "password": a.password or new_password(f"{a.name}'s first password: "),
            },
        )
    elif a.cmd == "user-remove":
        out = admin.call("DELETE", f"/api/v1/admin/users/{a.name}")
    elif a.cmd == "user-reset":
        out = admin.call(
            "PUT",
            f"/api/v1/admin/users/{a.name}/password",
            {
                "password": a.password
                or new_password(f"{a.name}'s temporary password: ")
            },
        )
    elif a.cmd == "claim":
        out = admin.call(
            "POST", "/api/v1/admin/claim", {"code": a.code, "group": a.group}
        )
    elif a.cmd == "join-token":
        out = admin.call(
            "POST",
            "/api/v1/admin/join-tokens",
            {"group": a.group, "uses": a.uses, "ttl_hours": a.ttl_hours},
        )
    elif a.cmd == "devices":
        out = admin.call("GET", "/api/v1/admin/devices")
    elif a.cmd == "group":
        out = admin.call(
            "PUT", f"/api/v1/admin/devices/{a.device}/group", {"group": a.group}
        )
    elif a.cmd == "upload":
        out = upload(admin, a.image, a.container, a.version, a.arch, a.release_key)
    elif a.cmd == "artifacts":
        out = admin.call("GET", "/api/v1/admin/artifacts")
    elif a.cmd == "commands":
        out = admin.call("GET", "/api/v1/admin/commands")
    elif a.cmd == "command":
        body = {"device": a.device, "action": a.action, "container": a.container}
        out = admin.call("POST", "/api/v1/admin/command", body)
    else:
        body = {"container": a.container, "group": a.group, "device": a.device}
        if a.cmd == "assign":
            body["version"] = a.version
        out = admin.call("POST", f"/api/v1/admin/{a.cmd}", body)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
