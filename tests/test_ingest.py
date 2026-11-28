"""GitHub ingest tests -- the network is always mocked."""

import io
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from codemap import ingest
from codemap.api import app
from codemap.ingest import IngestError, RepoRef, fetched_repo, parse_github_url

client = TestClient(app)
SAMPLE = Path(__file__).parent / "fixtures" / "sample_pkg"


def make_tarball(path: Path, members: dict[str, bytes | None], symlink=None):
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        if symlink:
            info = tarfile.TarInfo(symlink[0])
            info.type = tarfile.SYMTYPE
            info.linkname = symlink[1]
            tar.addfile(info)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/o/r", RepoRef("o", "r")),
        ("https://github.com/o/r.git", RepoRef("o", "r")),
        ("https://github.com/o/r/", RepoRef("o", "r")),
        ("https://www.github.com/o/my-repo.x", RepoRef("o", "my-repo.x")),
        ("https://github.com/o/r/tree/feat/x", RepoRef("o", "r", "feat/x")),
    ],
)
def test_parse_valid_urls(url, expected):
    assert parse_github_url(url) == expected


@pytest.mark.parametrize(
    "text",
    [
        "/local/path",
        "http://github.com/o/r",
        "https://evil.com/o/r",
        "https://github.com.evil.com/o/r",
        "https://github.com/o",
        "https://github.com/o/r/blob/main/x.py",
        "https://github.com/o/r; rm -rf /",
    ],
)
def test_parse_rejects_non_repo(text):
    assert parse_github_url(text) is None


def test_parse_rejects_dotdot_ref():
    with pytest.raises(IngestError):
        parse_github_url("https://github.com/o/r/tree/a/../b")


def fake_download(files, **kw):
    def _download(repo, dest):
        make_tarball(dest, files, **kw)

    return _download


def test_fetched_repo_extracts_and_cleans_up(monkeypatch):
    monkeypatch.setattr(
        ingest,
        "_download",
        fake_download({"o-r-abc/": None, "o-r-abc/a.py": b"x = 1\n"}),
    )
    with fetched_repo(RepoRef("o", "r")) as root:
        assert root.name == "r"
        assert (root / "a.py").read_text() == "x = 1\n"
        kept = root.parent
    assert not kept.exists()


def test_extract_skips_traversal_and_symlinks(monkeypatch):
    monkeypatch.setattr(
        ingest,
        "_download",
        fake_download(
            {"top/ok.py": b"y = 2\n", "top/../../escape.py": b"bad"},
            symlink=("top/link", "/etc/passwd"),
        ),
    )
    with fetched_repo(RepoRef("o", "r")) as root:
        assert (root / "ok.py").exists()
        assert not (root / "link").exists()
        assert not (root.parent.parent / "escape.py").exists()


def test_extract_enforces_size_limit(monkeypatch):
    monkeypatch.setattr(ingest, "MAX_EXTRACTED_BYTES", 10)
    monkeypatch.setattr(ingest, "_download", fake_download({"top/a.py": b"x" * 100}))
    with pytest.raises(IngestError) as exc, fetched_repo(RepoRef("o", "r")):
        pass
    assert exc.value.status == 413


def fake_github(monkeypatch, sha="a" * 40):
    """Mock the GitHub API and tarball download; returns the download-call log."""
    downloads = []

    def api(path, params=None):
        if path == "/repos/o/r":
            return {
                "full_name": "o/r",
                "default_branch": "main",
                "stargazers_count": 7,
                "description": "demo",
                "html_url": "https://github.com/o/r",
            }
        if path.startswith("/repos/o/r/commits/"):
            return {"sha": sha, "commit": {"message": "first line\nbody"}}
        if path == "/repos/o/r/branches":
            return [{"name": "main"}, {"name": "dev"}]
        if path == "/search/repositories":
            return {
                "items": [
                    {
                        "full_name": "o/r",
                        "description": "d",
                        "stargazers_count": 1,
                        "html_url": "https://github.com/o/r",
                    }
                ]
            }
        raise IngestError("not found", 404)

    def download(repo, dest):
        downloads.append(repo)
        members = {"o-r-1/": None}
        for f in SAMPLE.rglob("*.py"):
            members[f"o-r-1/{f.relative_to(SAMPLE).as_posix()}"] = f.read_bytes()
        make_tarball(dest, members)

    monkeypatch.setattr(ingest, "api_get", api)
    monkeypatch.setattr(ingest, "_download", download)
    return downloads


def test_api_analyze_github_url(monkeypatch):
    downloads = fake_github(monkeypatch, sha="b" * 40)
    r = client.post("/api/analyze", json={"path": "https://github.com/o/r"})
    assert r.status_code == 200
    body = r.json()
    assert body["repository_name"] == "o/r"
    assert body["stats"]["files_parsed"] >= 4
    assert body["source"]["sha"] == "b" * 40
    assert body["source"]["default_branch"] == "main"
    assert body["source"]["commit_message"] == "first line"
    assert downloads[0].ref == "b" * 40  # pinned to the resolved commit


def test_same_commit_is_cached(monkeypatch):
    downloads = fake_github(monkeypatch, sha="c" * 40)
    first = client.post("/api/analyze", json={"path": "https://github.com/o/r"}).json()
    second = client.post("/api/analyze", json={"path": "https://github.com/o/r"}).json()
    assert first["analysis_id"] == second["analysis_id"]
    assert len(downloads) == 1


def test_rate_limited_resolve_falls_back_to_ref(monkeypatch):
    downloads = fake_github(monkeypatch)

    def limited(path, params=None):
        raise IngestError("rate limited", 429)

    monkeypatch.setattr(ingest, "api_get", limited)
    r = client.post("/api/analyze", json={"path": "https://github.com/o/r/tree/dev"})
    assert r.status_code == 200
    assert downloads[0].ref == "dev"
    assert "source" not in r.json()


def test_branches_endpoint(monkeypatch):
    fake_github(monkeypatch)
    r = client.get("/api/github/branches", params={"repo": "https://github.com/o/r"})
    assert r.json() == {"repo": "o/r", "branches": ["main", "dev"]}
    bad = client.get("/api/github/branches", params={"repo": "/etc"})
    assert bad.status_code == 422


def test_search_endpoint(monkeypatch):
    fake_github(monkeypatch)
    r = client.get("/api/github/search", params={"q": "demo"})
    assert r.json()["results"][0]["full_name"] == "o/r"
    assert client.get("/api/github/search", params={"q": "  "}).status_code == 422


def test_api_maps_ingest_errors(monkeypatch):
    def download(repo, dest):
        raise IngestError("Repository or ref not found", 404)

    def api(path, params=None):
        raise IngestError("Repository or ref not found", 404)

    monkeypatch.setattr(ingest, "api_get", api)
    monkeypatch.setattr(ingest, "_download", download)
    r = client.post("/api/analyze", json={"path": "https://github.com/o/missing"})
    assert r.status_code == 404
