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
        ingest, "_download", fake_download({"o-r-abc/": None, "o-r-abc/a.py": b"x = 1\n"})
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
    monkeypatch.setattr(
        ingest, "_download", fake_download({"top/a.py": b"x" * 100})
    )
    with pytest.raises(IngestError) as exc, fetched_repo(RepoRef("o", "r")):
        pass
    assert exc.value.status == 413


def test_api_analyze_github_url(monkeypatch):
    def download(repo, dest):
        members = {"o-r-1/": None}
        for f in SAMPLE.rglob("*.py"):
            members[f"o-r-1/{f.relative_to(SAMPLE).as_posix()}"] = f.read_bytes()
        make_tarball(dest, members)

    monkeypatch.setattr(ingest, "_download", download)
    r = client.post("/api/analyze", json={"path": "https://github.com/o/r"})
    assert r.status_code == 200
    body = r.json()
    assert body["repository_name"] == "o/r"
    assert body["stats"]["files_parsed"] >= 4


def test_api_maps_ingest_errors(monkeypatch):
    def download(repo, dest):
        raise IngestError("Repository or ref not found", 404)

    monkeypatch.setattr(ingest, "_download", download)
    r = client.post("/api/analyze", json={"path": "https://github.com/o/missing"})
    assert r.status_code == 404
