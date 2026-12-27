"""Claiming: a device enrolls without a join token, shows its claim code,
an admin (logged in, default admin/admin) claims it into a group."""

import base64

from aember_fleet import cli, security
from aember_fleet.app import DEFAULT_USER

from test_api import ARCH, Device, fleet  # noqa: F401  (fixture)


def login(client, user="admin", password="admin"):
    r = client.post("/api/v1/admin/login", json={"user": user, "password": password})
    return r


TEST_PASSWORD = "a-test-secret"


def session(client):
    """The admin's session, past the first login's password change."""
    r = login(client, password=TEST_PASSWORD)
    if r.status_code == 200:
        return {"Authorization": "Bearer " + r.json()["token"]}
    r = login(client)
    assert r.status_code == 200, r.text
    first = {"Authorization": "Bearer " + r.json()["token"]}
    r = client.put(
        "/api/v1/admin/password", json={"password": TEST_PASSWORD}, headers=first
    )
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_claim_code_vector():
    # The same vector is in aember-auth's tests (fleet-client).
    pub = base64.b64encode(bytes(range(32))).decode()
    assert security.claim_code(pub) == "7I3R-DQA4"
    assert security.normalize_claim_code(" 7i3r dqa4 ") == "7I3R-DQA4"
    assert security.normalize_claim_code("7I3R-DQA4") == "7I3R-DQA4"


def test_default_user_and_login(fleet):
    client, _, _, _ = fleet
    assert DEFAULT_USER == ("admin", "admin")
    r = login(client)
    assert r.status_code == 200 and r.json()["default_password"] is True
    assert login(client, password="wrong").status_code == 401
    assert login(client, user="nobody").status_code == 401
    admin = session(client)
    assert client.get("/api/v1/admin/devices", headers=admin).status_code == 200
    # A device token is no admin session, and nonsense neither.
    assert (
        client.get(
            "/api/v1/admin/devices", headers={"Authorization": "Bearer x.y"}
        ).status_code
        == 401
    )


def test_change_password(fleet):
    client, admin_token, _, _ = fleet
    admin = session(client)
    assert (
        client.put(
            "/api/v1/admin/password", json={"password": "short"}, headers=admin
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/api/v1/admin/password", json={"password": "a-new-secret"}, headers=admin
        ).status_code
        == 200
    )
    assert login(client).status_code == 401
    r = login(client, password="a-new-secret")
    assert r.status_code == 200 and r.json()["default_password"] is False
    # The admin token (scripts) has no user to change.
    assert (
        client.put(
            "/api/v1/admin/password",
            json={"password": "another-one"},
            headers=admin_token,
        ).status_code
        == 422
    )


def test_unclaimed_device_waits_until_claimed(fleet):
    client, _, _, _ = fleet
    admin = session(client)
    dev = Device(client)
    r = dev.enroll("")
    assert r.status_code == 200 and r.json()["claimed"] is False
    # Logged in it isn't: the token is refused until it is claimed.
    nonce = client.post("/api/v1/auth/challenge", json={"device_id": dev.id}).json()[
        "nonce"
    ]
    sig = security.b64(dev.key.sign(security.challenge_message(dev.id, nonce)))
    r = client.post(
        "/api/v1/auth/token",
        json={"device_id": dev.id, "nonce": nonce, "signature": sig},
    )
    assert r.status_code == 403 and r.json()["detail"] == "unclaimed"
    # The admin sees it with its code, claims it by that code.
    listed = client.get("/api/v1/admin/devices", headers=admin).json()["devices"]
    assert listed[0]["claimed"] is False
    code = listed[0]["claim_code"]
    assert code == security.claim_code(dev.pub)
    r = client.post(
        "/api/v1/admin/claim",
        json={"code": code.lower().replace("-", " "), "group": "home"},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    assert r.json()["claimed"] is True and r.json()["group"] == "home"
    assert "claim_code" not in r.json()
    assert dev.login()  # now it gets a token
    # Claimed once: the code no longer claims anything.
    assert (
        client.post(
            "/api/v1/admin/claim", json={"code": code}, headers=admin
        ).status_code
        == 404
    )
    # Enrolling again (lost its state) gives the same, claimed device.
    assert dev.enroll("").json()["device_id"] == dev.id


def test_claim_needs_an_admin(fleet):
    client, _, _, _ = fleet
    dev = Device(client)
    dev.enroll("")
    code = security.claim_code(dev.pub)
    assert client.post("/api/v1/admin/claim", json={"code": code}).status_code == 401


def test_wrong_codes_are_rate_limited(fleet):
    client, _, _, _ = fleet
    admin = session(client)
    for _ in range(10):
        assert (
            client.post(
                "/api/v1/admin/claim", json={"code": "AAAA-AAAA"}, headers=admin
            ).status_code
            == 404
        )
    dev = Device(client)
    dev.enroll("")
    # Even the right code waits now: guessing 40 bits needs ~10^11 tries.
    assert (
        client.post(
            "/api/v1/admin/claim",
            json={"code": security.claim_code(dev.pub)},
            headers=admin,
        ).status_code
        == 429
    )


def test_unclaimed_devices_expire(fleet):
    client, _, _, data = fleet
    admin = session(client)
    dev = Device(client)
    dev.enroll("")
    store = client.app.state.data.store
    store._q("UPDATE devices SET enrolled = enrolled - ?", (8 * 24 * 3600,))
    code = security.claim_code(dev.pub)
    assert (
        client.post(
            "/api/v1/admin/claim", json={"code": code}, headers=admin
        ).status_code
        == 404
    )
    assert client.get("/api/v1/admin/devices", headers=admin).json()["devices"] == []


def test_join_token_devices_are_claimed(fleet):
    client, admin_token, _, _ = fleet
    token = client.post(
        "/api/v1/admin/join-tokens", json={"group": "lab"}, headers=admin_token
    ).json()["token"]
    dev = Device(client)
    assert dev.enroll(token).status_code == 200
    assert dev.login()


def test_old_database_gets_the_claimed_column(tmp_path):
    # Migration: a fleet.db from before claiming has no "claimed"
    # column; its devices are claimed ones.
    import sqlite3
    from aember_fleet.store import Store

    db = tmp_path / "fleet.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE devices (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
        " public_key TEXT NOT NULL UNIQUE, grp TEXT NOT NULL, arch TEXT NOT NULL,"
        " info TEXT NOT NULL, enrolled REAL NOT NULL, last_seen REAL, status TEXT)"
    )
    con.execute("INSERT INTO devices VALUES ('d1','n','k','g','a','{}',0,NULL,NULL)")
    con.commit()
    con.close()
    assert Store(db).device("d1")["claimed"] == 1


def test_cli_session_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert cli.read_session("https://localhost:8443") is None
    cli._write_private(
        cli.session_file(), b'{"server": "https://localhost:8443", "token": "t"}'
    )
    assert cli.read_session("https://localhost:8443/") == "t"
    assert cli.read_session("https://other:8443") is None
    assert (cli.session_file().stat().st_mode & 0o777) == 0o600
