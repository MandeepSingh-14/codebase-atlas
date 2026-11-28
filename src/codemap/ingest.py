"""Fetch a public GitHub repository into a temporary directory for analysis.

Safety properties: only github.com URLs are accepted, only GitHub's own API and
codeload hosts are contacted (including across redirects), download and
extraction sizes are capped, and archive members that are links, devices, or
escape the destination are skipped.
"""

from __future__ import annotations

import json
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


def _headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "codebase-cartographer",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_error(exc: urllib.error.HTTPError, what: str) -> IngestError:
    if exc.code == 404:
        return IngestError(f"Repository or ref not found (or private): {what}", 404)
    if exc.code in (403, 429):
        return IngestError(
            "GitHub rate limit reached. Set GITHUB_TOKEN or try again later.", 429
        )
    return IngestError(f"GitHub returned HTTP {exc.code}.", 502)


def api_get(path: str, params: dict[str, str] | None = None):
    """GET a JSON document from api.github.com (path starts with '/')."""
    url = "https://api.github.com" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    opener = urllib.request.build_opener(_HostCheckedRedirect)
    try:
        with opener.open(
            urllib.request.Request(url, headers=_headers()), timeout=DOWNLOAD_TIMEOUT
        ) as response:
            return json.loads(response.read(5 * 1024 * 1024))
    except urllib.error.HTTPError as exc:
        raise _http_error(exc, path) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise IngestError("Could not reach GitHub.", 502) from exc


def _check_ref(ref: str | None) -> str:
    if ref and not _REF_RE.match(ref):
        raise IngestError("Invalid branch, tag, or commit.")
    return ref or ""


def resolve_commit(repo: RepoRef) -> dict:
    """Return repo metadata and the commit SHA the ref currently points at."""
    ref = _check_ref(repo.ref)
    base = f"/repos/{repo.owner}/{repo.repo}"
    info = api_get(base)
    target = ref or info.get("default_branch") or "HEAD"
    commit = api_get(f"{base}/commits/{urllib.parse.quote(target, safe='')}")
    return {
        "slug": info.get("full_name", repo.slug),
        "description": info.get("description"),
        "stars": info.get("stargazers_count"),
        "default_branch": info.get("default_branch"),
        "private": bool(info.get("private")),
        "html_url": info.get("html_url"),
        "ref": target,
        "sha": commit.get("sha"),
        "commit_message": next(
            iter(((commit.get("commit") or {}).get("message") or "").splitlines()), ""
        ),
    }


def list_branches(repo: RepoRef) -> list[str]:
    data = api_get(f"/repos/{repo.owner}/{repo.repo}/branches", {"per_page": "100"})
    return [b["name"] for b in data if isinstance(b, dict) and "name" in b]


def search_repos(query: str) -> list[dict]:
    query = query.strip()
    if not query or len(query) > 200:
        raise IngestError("Search query must be 1-200 characters.", 422)
    data = api_get(
        "/search/repositories",
        {"q": f"{query} language:python", "per_page": "10", "sort": "stars"},
    )
    return [
        {
            "full_name": r["full_name"],
            "description": r.get("description"),
            "stars": r.get("stargazers_count"),
            "url": r["html_url"],
        }
        for r in data.get("items", [])
    ]


def _download(repo: RepoRef, dest: Path) -> None:
    ref = _check_ref(repo.ref)
    url = f"https://api.github.com/repos/{repo.owner}/{repo.repo}/tarball/{ref}"
    opener = urllib.request.build_opener(_HostCheckedRedirect)
    try:
        with (
            opener.open(
                urllib.request.Request(url, headers=_headers()),
                timeout=DOWNLOAD_TIMEOUT,
            ) as response,
            dest.open("wb") as out,
        ):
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
        raise _http_error(exc, repo.slug) from exc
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
