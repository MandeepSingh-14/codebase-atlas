"""Fetch a public GitHub repository into a temporary directory for analysis.

Safety properties: only github.com URLs are accepted, only GitHub's own API and
codeload hosts are contacted (including across redirects), download and
extraction sizes are capped, and archive members that are links, devices, or
escape the destination are skipped.
"""

from __future__ import annotations

import os
import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 200 * 1024 * 1024
MAX_FILES = 20_000
DOWNLOAD_TIMEOUT = 30
ALLOWED_HOSTS = {"api.github.com", "codeload.github.com"}

_NAME = r"[A-Za-z0-9_.-]+"
_URL_RE = re.compile(
    rf"^https://(?:www\.)?github\.com/(?P<owner>{_NAME})/(?P<repo>{_NAME}?)"
    rf"(?:\.git)?(?:/tree/(?P<ref>[A-Za-z0-9_./-]+))?/?$"
)
_REF_RE = re.compile(r"^[A-Za-z0-9_./-]{1,200}$")


class IngestError(Exception):
    """A user-facing problem fetching the repository; carries an HTTP status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class RepoRef:
    owner: str
    repo: str
    ref: str | None = None

    @property
    def name(self) -> str:
        return self.repo

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"


def parse_github_url(text: str) -> RepoRef | None:
    """Return a RepoRef for a GitHub repo URL, or None if it isn't one."""
    match = _URL_RE.match(text.strip())
    if not match:
        return None
    owner, repo, ref = match["owner"], match["repo"], match["ref"]
    if repo in {".", ".."} or owner in {".", ".."} or (ref and ".." in ref.split("/")):
        raise IngestError("Invalid GitHub repository URL.")
    return RepoRef(owner, repo, ref)


class _HostCheckedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
            raise IngestError("Refusing redirect to an unexpected host.", 502)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(repo: RepoRef, dest: Path) -> None:
    ref = repo.ref or ""
    if ref and not _REF_RE.match(ref):
        raise IngestError("Invalid branch, tag, or commit.")
    url = f"https://api.github.com/repos/{repo.owner}/{repo.repo}/tarball/{ref}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "codebase-cartographer",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    opener = urllib.request.build_opener(_HostCheckedRedirect)
    try:
        with opener.open(
            urllib.request.Request(url, headers=headers), timeout=DOWNLOAD_TIMEOUT
        ) as response, dest.open("wb") as out:
            total = 0
            while chunk := response.read(64 * 1024):
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise IngestError(
                        f"Repository archive exceeds {MAX_DOWNLOAD_BYTES // 2**20} MB.",
                        413,
                    )
                out.write(chunk)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise IngestError(
                f"Repository or ref not found (or private): {repo.slug}", 404
            ) from exc
        if exc.code in (403, 429):
            raise IngestError(
                "GitHub rate limit reached. Set GITHUB_TOKEN or try again later.", 429
            ) from exc
        raise IngestError(f"GitHub returned HTTP {exc.code}.", 502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise IngestError("Could not reach GitHub.", 502) from exc


def _extract(archive: Path, dest: Path) -> Path:
    """Extract regular files only; return the single top-level directory."""
    files = 0
    size = 0
    root = dest.resolve()
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                if not (member.isfile() or member.isdir()):
                    continue  # skip symlinks, hardlinks, devices
                target = (dest / member.name).resolve()
                if root != target and root not in target.parents:
                    continue  # path traversal
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                files += 1
                size += member.size
                if files > MAX_FILES or size > MAX_EXTRACTED_BYTES:
                    raise IngestError("Repository is too large to analyze.", 413)
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    continue
                with source, target.open("wb") as out:
                    shutil.copyfileobj(source, out)
    except tarfile.TarError as exc:
        raise IngestError("Downloaded archive was not a valid tarball.", 502) from exc
    entries = [p for p in dest.iterdir() if p.is_dir()]
    if len(entries) != 1:
        raise IngestError("Unexpected archive layout.", 502)
    return entries[0]


@contextmanager
def fetched_repo(repo: RepoRef) -> Iterator[Path]:
    """Yield a directory containing the repo; always cleaned up afterwards."""
    tmp = Path(tempfile.mkdtemp(prefix="codemap-"))
    try:
        archive = tmp / "repo.tar.gz"
        _download(repo, archive)
        extracted = tmp / "src"
        extracted.mkdir()
        top = _extract(archive, extracted)
        # Rename to the repo name so package-root detection sees a sensible name.
        named = tmp / repo.repo
        top.rename(named)
        yield named
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
