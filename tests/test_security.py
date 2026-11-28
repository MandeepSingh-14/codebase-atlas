import base64
from pathlib import Path

from fastapi.testclient import TestClient

from codemap import security
from codemap.api import app

client = TestClient(app)
SAMPLE = str(Path(__file__).parent / "fixtures" / "sample_pkg")


def basic(user, password):
    return {
        "Authorization": "Basic "
        + base64.b64encode(f"{user}:{password}".encode()).decode()
    }


def test_no_password_means_open(monkeypatch):
    monkeypatch.delenv("CODEMAP_PASSWORD", raising=False)
    assert client.get("/").status_code == 200


def test_basic_auth(monkeypatch):
    monkeypatch.setenv("CODEMAP_PASSWORD", "s3cret")
    assert client.get("/").status_code == 401
    assert client.get("/").headers["www-authenticate"].startswith("Basic")
    assert client.get("/", headers=basic("codemap", "wrong")).status_code == 401
    assert client.get("/", headers={"Authorization": "Basic !!!"}).status_code == 401
    assert client.get("/", headers=basic("codemap", "s3cret")).status_code == 200
    assert client.get("/api/health").status_code == 200  # probes stay open


def test_security_headers():
    r = client.get("/api/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_local_paths_can_be_disabled(monkeypatch):
    monkeypatch.setenv("CODEMAP_ALLOW_LOCAL", "0")
    r = client.post("/api/analyze", json={"path": SAMPLE})
    assert r.status_code == 403


def test_local_root_allowlist(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEMAP_LOCAL_ROOT", str(tmp_path))
    assert client.post("/api/analyze", json={"path": SAMPLE}).status_code == 403
    monkeypatch.setenv("CODEMAP_LOCAL_ROOT", str(Path(SAMPLE).parent))
    assert client.post("/api/analyze", json={"path": SAMPLE}).status_code == 200


def test_rate_limit(monkeypatch):
    monkeypatch.setenv("CODEMAP_RATE_LIMIT", "2")
    security._hits.clear()
    codes = [
        client.post("/api/analyze", json={"path": "/nope"}).status_code
        for _ in range(4)
    ]
    assert codes[:2] == [400, 400] and codes[2:] == [429, 429]
    assert client.get("/api/health").status_code == 200
    security._hits.clear()
