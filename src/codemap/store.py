"""SQLite persistence for finished analyses.

An analysis is immutable once built, so it is stored as one compressed row.
Reads are served from the in-process LRU in `api` first; this table is what
survives restarts and lets a commit be parsed once across process lifetimes.

CODEMAP_DB         database path (default ~/.codemap/atlas.db)
CODEMAP_MAX_STORED analyses to keep, oldest pruned first (default 200)
"""

from __future__ import annotations

import json
import os
import sqlite3
import zlib
from contextlib import closing
from pathlib import Path
from threading import Lock

from codemap.knowledge import Analysis

# Bump when parser or graph output changes, so stored commits are re-analyzed.
ANALYZER_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS analyses (
    id          TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    slug        TEXT,
    sha         TEXT,
    seed        INTEGER NOT NULL,
    analyzer    INTEGER NOT NULL,
    repo_id     TEXT NOT NULL,
    repo_name   TEXT NOT NULL,
    graph       BLOB NOT NULL,
    sources     BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS analyses_commit ON analyses (slug, sha, seed, analyzer);
CREATE INDEX IF NOT EXISTS analyses_created ON analyses (created_at);
"""

_ready: set[str] = set()
_ready_lock = Lock()


def _pack(value) -> bytes:
    return zlib.compress(json.dumps(value, separators=(",", ":")).encode(), 6)


def _unpack(blob: bytes):
    return json.loads(zlib.decompress(blob))


class Store:
    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(
            path
            or os.environ.get("CODEMAP_DB")
            or Path.home() / ".codemap" / "atlas.db"
        )
        self.keep = int(os.environ.get("CODEMAP_MAX_STORED", "200"))
        with _ready_lock:
            if str(self.path) not in _ready:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with closing(self._connect()) as db, db:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.executescript(_SCHEMA)
                _ready.add(str(self.path))

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def save(
        self,
        analysis: Analysis,
        *,
        slug: str | None = None,
        sha: str | None = None,
        seed: int = 0,
    ) -> None:
        graph = analysis.graph
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO analyses VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    analysis.id,
                    graph["created_at"],
                    slug.casefold() if slug else None,
                    sha,
                    seed,
                    ANALYZER_VERSION,
                    graph["repository_id"],
                    graph["repository_name"],
                    _pack(graph),
                    _pack(analysis.sources),
                ),
            )
            db.execute(
                "DELETE FROM analyses WHERE id NOT IN "
                "(SELECT id FROM analyses ORDER BY created_at DESC LIMIT ?)",
                (self.keep,),
            )

    def load(self, analysis_id: str) -> Analysis | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT graph, sources FROM analyses WHERE id = ?", (analysis_id,)
            ).fetchone()
        if row is None:
            return None
        return Analysis(analysis_id, _unpack(row["graph"]), _unpack(row["sources"]))

    def find_commit(self, slug: str, sha: str, seed: int) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT id FROM analyses WHERE slug = ? AND sha = ? AND seed = ? "
                "AND analyzer = ? ORDER BY created_at DESC LIMIT 1",
                (slug.casefold(), sha, seed, ANALYZER_VERSION),
            ).fetchone()
        return row["id"] if row else None

    def recent(self, limit: int = 50) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT id, repo_id, repo_name, created_at FROM analyses "
                "ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "analysis_id": r["id"],
                "repository_id": r["repo_id"],
                "repository_name": r["repo_name"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
