"""Users for a customer's server: the default admin must change its
password, failed logins are limited, admins and viewers, a new password
ends the old sessions."""

from fastapi.testclient import TestClient

from aember_fleet import app as app_module
from aember_fleet import cli
from aember_fleet.app import create_app

from test_api import fleet  # noqa: F401  (fixture)
from test_claim import TEST_PASSWORD, login, session


def bearer(r):
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_default_admin_must_change_its_password(fleet):
    client, _, _, _ = fleet
    r = login(client)
    assert r.status_code == 200
    assert r.json()["must_change"] is True and r.json()["role"] == "admin"
    first = bearer(r)
    # Nothing but the password change until then.
    for path in ("/api/v1/admin/devices", "/api/v1/admin/users"):
        r = client.get(path, headers=first)
        assert r.status_code == 403 and "change the default password" in r.text
    assert (
        client.post(
            "/api/v1/admin/claim", json={"code": "AAAA-BBBB"}, headers=first
        ).status_code
        == 403
    )
    # Not the same again.
    r = client.put("/api/v1/admin/password", json={"password": "admin"}, headers=first)
    assert r.status_code == 422
    r = client.put(
        "/api/v1/admin/password", json={"password": TEST_PASSWORD}, headers=first
    )
    assert r.status_code == 200
    fresh = bearer(r)
    assert client.get("/api/v1/admin/devices", headers=fresh).status_code == 200
    # The old session ended with the old password; the old password too.
    assert client.get("/api/v1/admin/devices", headers=first).status_code == 401
    assert login(client).status_code == 401
    r = login(client, password=TEST_PASSWORD)
    assert r.status_code == 200 and r.json()["must_change"] is False


def test_admin_password_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv(app_module.ADMIN_PASSWORD_ENV, raising=False)
    data = tmp_path / "data"
    cli.init(data, "fleet.test", [], tmp_path / "release.key", "chosen-at-deploy")
    client = TestClient(create_app(data))
    assert login(client).status_code == 401
    r = login(client, password="chosen-at-deploy")
    assert r.status_code == 200 and r.json()["must_change"] is False
    # Too short: ignored, the default (to be changed) instead.
    data2 = tmp_path / "data2"
    monkeypatch.setenv(app_module.ADMIN_PASSWORD_ENV, "short")
    cli.init(data2, "fleet.test", [], tmp_path / "release2.key")
    r = login(TestClient(create_app(data2)))
    assert r.status_code == 200 and r.json()["must_change"] is True


def test_old_servers_admin_on_the_default_must_change(tmp_path):
    from aember_fleet import security
    from aember_fleet.store import Store

    data = tmp_path / "data"
    cli.init(data, "fleet.test", [], tmp_path / "release.key")
    # As a server before roles left it: admin/admin, nothing to change.
    Store(data / "fleet.db").set_user("admin", security.hash_password("admin"))
    r = login(TestClient(create_app(data)))
    assert r.status_code == 200 and r.json()["must_change"] is True


def test_failed_logins_are_limited(fleet):
    client, _, _, _ = fleet
    session(client)  # the admin's password is TEST_PASSWORD now
    for _ in range(app_module.LOGIN_FAILURES_PER_USER):
        assert login(client, password="guess-again").status_code == 401
    # Locked for this user, even with the right password.
    r = login(client, password=TEST_PASSWORD)
    assert r.status_code == 429 and "15 minutes" in r.text
    # Other names still log in until the address's own limit.
    # session() failed once (it tries TEST_PASSWORD before the default).
    left = app_module.LOGIN_FAILURES_PER_IP - app_module.LOGIN_FAILURES_PER_USER - 1
    for i in range(left):
        assert login(client, user=f"guess{i}", password="x").status_code == 401
    # Then the address is locked, whatever the name.
    assert login(client, user="someone", password="x").status_code == 429


def test_failures_expire(fleet, monkeypatch):
    client, _, _, _ = fleet
    session(client)
    now = [1_000_000.0]
    monkeypatch.setattr(app_module.time, "time", lambda: now[0])
    for _ in range(app_module.LOGIN_FAILURES_PER_USER):
        login(client, password="nope")
    assert login(client, password=TEST_PASSWORD).status_code == 429
    now[0] += app_module.LOGIN_WINDOW + 1
    assert login(client, password=TEST_PASSWORD).status_code == 200


def test_admins_and_viewers(fleet):
    client, admin_token, _, _ = fleet
    admin = session(client)
    r = client.post(
        "/api/v1/admin/users",
        json={"name": "vera", "password": "first-password", "role": "viewer"},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    assert (
        client.post(
            "/api/v1/admin/users",
            json={"name": "vera", "password": "first-password", "role": "viewer"},
            headers=admin,
        ).status_code
        == 409
    )
    for bad in (
        {"name": "Vera!", "password": "first-password", "role": "viewer"},
        {"name": "otto", "password": "short", "role": "viewer"},
        {"name": "otto", "password": "first-password", "role": "root"},
    ):
        r = client.post("/api/v1/admin/users", json=bad, headers=admin)
        assert r.status_code == 422
    listed = client.get("/api/v1/admin/users", headers=admin).json()["users"]
    assert [(u["name"], u["role"], u["must_change"]) for u in listed] == [
        ("admin", "admin", False),
        ("vera", "viewer", True),
    ]

    # Vera: her own password first, then she sees but changes nothing.
    r = login(client, user="vera", password="first-password")
    assert r.json()["must_change"] is True and r.json()["role"] == "viewer"
    r = client.put(
        "/api/v1/admin/password", json={"password": "veras-own-pass"}, headers=bearer(r)
    )
    vera = bearer(r)
    for path in (
        "/api/v1/admin/devices",
        "/api/v1/admin/artifacts",
        "/api/v1/admin/assignments",
    ):
        assert client.get(path, headers=vera).status_code == 200
    for method, path, body in (
        ("POST", "/api/v1/admin/claim", {"code": "AAAA-BBBB"}),
        (
            "POST",
            "/api/v1/admin/assign",
            {"container": "c", "version": "1", "group": "g"},
        ),
        ("POST", "/api/v1/admin/join-tokens", {}),
        ("GET", "/api/v1/admin/users", None),
        ("DELETE", "/api/v1/admin/users/admin", None),
    ):
        r = client.request(method, path, json=body, headers=vera)
        assert r.status_code == 403 and "admin" in r.text, (path, r.text)

    # A forgotten password: the admin sets a temporary one, to be changed.
    r = client.put(
        "/api/v1/admin/users/vera/password",
        json={"password": "temporary-one"},
        headers=admin,
    )
    assert r.status_code == 200
    assert client.get("/api/v1/admin/devices", headers=vera).status_code == 401
    assert login(client, user="vera", password="temporary-one").json()["must_change"]

    # Removing: not yourself, not the last admin; the admin token still works.
    assert client.delete("/api/v1/admin/users/admin", headers=admin).status_code == 422
    assert client.delete("/api/v1/admin/users/nobody", headers=admin).status_code == 404
    assert client.delete("/api/v1/admin/users/vera", headers=admin).status_code == 200
    assert login(client, user="vera", password="temporary-one").status_code == 401
    assert (
        client.delete("/api/v1/admin/users/admin", headers=admin_token).status_code
        == 422
    )
    assert client.get("/api/v1/admin/users", headers=admin_token).status_code == 200
