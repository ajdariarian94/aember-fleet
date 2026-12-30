"""The admin web page: served with a strict CSP, only its own files; the
assignments listing it uses."""

from test_api import ARCH, fleet, upload  # noqa: F401  (fixture)


def test_page_and_files(fleet):
    client, _, _, _ = fleet
    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert '<script src="/web/app.js"' in r.text
    # Regression: an inline style, which the page's own CSP refuses.
    assert "style=" not in r.text
    for name, kind in (("app.js", "text/javascript"), ("app.css", "text/css")):
        r = client.get(f"/web/{name}")
        assert r.status_code == 200 and r.headers["content-type"].startswith(kind)
    # Nothing else is served from the package.
    for bad in ("/web/../app.py", "/web/index.htm", "/web/%2e%2e%2fapp.py", "/web/"):
        assert client.get(bad).status_code == 404


def test_page_writes_device_text_safely():
    # Device names and codes come from devices: never through innerHTML.
    from pathlib import Path
    import aember_fleet

    js = (Path(aember_fleet.__file__).parent / "web" / "app.js").read_text()
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js
    assert "eval(" not in js


def test_assignments_listing(fleet, tmp_path):
    client, admin, key, _ = fleet
    assert client.get("/api/v1/admin/assignments").status_code == 401
    upload(client, admin, key, tmp_path, "aember-clock", "0.2.0")
    r = client.post(
        "/api/v1/admin/assign",
        json={"container": "aember-clock", "version": "0.2.0", "group": "home"},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    listed = client.get("/api/v1/admin/assignments", headers=admin).json()[
        "assignments"
    ]
    assert listed == [
        {
            "kind": "group",
            "target": "home",
            "container": "aember-clock",
            "version": "0.2.0",
        }
    ]
