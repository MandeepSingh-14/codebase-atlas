"""Local codebase analysis, source snapshots, narration and grounded chat API."""

from __future__ import annotations

import hashlib
import logging
import os
import time
from collections import OrderedDict
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from codemap import explore
from codemap.graph.builder import serialize_for_frontend
from codemap.ingest import (
    IngestError,
    RepoRef,
    fetched_repo,
    list_branches,
    parse_github_url,
    resolve_commit,
    search_repos,
)
from codemap.jobs import JobError, JobRunner, QueueFull
from codemap.knowledge import Analysis, Evidence
from codemap.llm.chat import ask, configured_model
from codemap.llm.narrator import explain_node, llm_available
from codemap.obs import configure_logging, observe, record_analysis, render_metrics
from codemap.parser.ast_parser import AnalysisTimeout, parse_repo
from codemap.security import check_local_path, guard
from codemap.store import Store

load_dotenv(Path(__file__).resolve().parents[2] / ".env")
app = FastAPI(title="Codebase Cartographer", version="0.2.0")
app.middleware("http")(guard)
app.middleware("http")(observe)  # added last, so it wraps auth and rate limiting
configure_logging()
log = logging.getLogger("codemap.api")
STATIC_DIR = Path(__file__).parent / "static"
# Hot cache in front of the SQLite store; analysis IDs isolate browser tabs.
MAX_ANALYSES = 8
_analyses: OrderedDict[str, Analysis] = OrderedDict()
_cache_lock = Lock()
_last_analysis_id: str | None = None
jobs = JobRunner()


class AnalyzeRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    layout_seed: int = 42


class ExplainRequest(BaseModel):
    node_id: str
    analysis_id: str | None = None  # Backward compatibility for the original API.


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=12000)


class ChatRequest(BaseModel):
    analysis_id: str
    question: str = Field(min_length=1, max_length=2000)
    selected_node_id: str | None = None
    history: list[Turn] = Field(default_factory=list, max_length=8)


def _remember(analysis: Analysis) -> None:
    with _cache_lock:
        _analyses[analysis.id] = analysis
        _analyses.move_to_end(analysis.id)
        while len(_analyses) > MAX_ANALYSES:
            _analyses.popitem(last=False)


def get_analysis(analysis_id: str | None) -> Analysis:
    with _cache_lock:
        analysis = _analyses.get(analysis_id)
        if analysis is not None:
            _analyses.move_to_end(analysis.id)
            return analysis
    analysis = Store().load(analysis_id) if analysis_id else None
    if analysis is None:
        raise HTTPException(
            404, "Analysis expired or unknown. Analyze the repository again."
        )
    _remember(analysis)
    return analysis


@app.get("/api/health")
def health():
    return {
        "status": "healthy",
        "llm_available": llm_available(),
        "model": configured_model(),
    }


def run_analysis(path: str, layout_seed: int) -> dict:
    """Analyze a local path or GitHub URL; returns the graph payload."""
    started = time.perf_counter()
    ok = False
    try:
        payload = _run_analysis(path, layout_seed)
        ok = True
        return payload
    finally:
        record_analysis(time.perf_counter() - started, ok)


def _run_analysis(path: str, layout_seed: int) -> dict:
    cleaned = path.strip().strip('"').strip("'").strip()
    try:
        repo = parse_github_url(cleaned)
    except IngestError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    github_meta = None
    if repo is None:
        root = Path(cleaned).expanduser()
        if not cleaned or not root.is_dir():
            raise HTTPException(400, f"Not a directory: {cleaned}")
        check_local_path(root)
        source_ctx = nullcontext(root)
    else:
        try:
            github_meta = resolve_commit(repo)
        except IngestError as exc:
            # Missing repos fail fast; rate limits/outages fall back to the ref.
            if exc.status == 404:
                raise HTTPException(exc.status, str(exc)) from exc
        if github_meta and github_meta["sha"]:
            cached_id = Store().find_commit(
                github_meta["slug"], github_meta["sha"], layout_seed
            )
            if cached_id:
                try:
                    return get_analysis(cached_id).graph
                except HTTPException:
                    pass  # pruned between lookup and load; re-analyze
            repo = RepoRef(repo.owner, repo.repo, github_meta["sha"])
        source_ctx = fetched_repo(repo)
    try:
        with source_ctx as root:
            parsed = parse_repo(root, deadline=time.monotonic() + _timeout())
            resolved = root.resolve()
            repo_name = repo.slug if repo else resolved.name
            repo_key = (
                f"github:{repo.slug}@{repo.ref or 'default'}".casefold()
                if repo
                else str(resolved).casefold()
            )
    except IngestError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except AnalysisTimeout as exc:
        raise HTTPException(
            422, f"Analysis exceeded {_timeout():.0f}s; the repository is too large."
        ) from exc
    if parsed.files_parsed == 0:
        raise HTTPException(422, "No parseable Python files found under that path.")
    payload = serialize_for_frontend(parsed, layout_seed=layout_seed)
    analysis_id = uuid4().hex
    payload["analysis_id"] = analysis_id
    payload["repository_id"] = hashlib.sha256(repo_key.encode()).hexdigest()
    payload["repository_name"] = repo_name
    if github_meta:
        payload["source"] = {"type": "github", **github_meta}
    payload["created_at"] = datetime.now(UTC).isoformat()
    payload["unresolved_names"] = parsed.unresolved_names
    payload["diagnostics"] = parsed.diagnostics[:1000]
    payload["overview"] = explore.overview(payload)
    analysis = Analysis(analysis_id, payload, parsed.sources)
    global _last_analysis_id
    _remember(analysis)
    _last_analysis_id = analysis_id
    Store().save(
        analysis,
        slug=github_meta["slug"] if github_meta else None,
        sha=github_meta["sha"] if github_meta else None,
        seed=layout_seed,
    )
    log.info(
        "analysis complete",
        extra={
            "analysis_id": analysis_id,
            "repo": repo_name,
            "files": parsed.files_parsed,
            "nodes": len(payload["nodes"]),
            "edges": len(payload["edges"]),
        },
    )
    return payload


def _timeout() -> float:
    return float(os.environ.get("CODEMAP_ANALYSIS_TIMEOUT", "60"))


@app.post("/api/analyze")
def analyze(req: AnalyzeRequest):
    """Synchronous analysis, kept for scripts. The UI uses /api/jobs."""
    return run_analysis(req.path, req.layout_seed)


def _job_body(path: str, layout_seed: int) -> str:
    try:
        return run_analysis(path, layout_seed)["analysis_id"]
    except HTTPException as exc:
        raise JobError(str(exc.detail), exc.status_code) from exc


@app.post("/api/jobs", status_code=202)
def submit_job(req: AnalyzeRequest):
    try:
        job = jobs.submit(lambda: _job_body(req.path, req.layout_seed))
    except QueueFull as exc:
        raise HTTPException(503, "Server is busy. Try again shortly.") from exc
    return job.view()


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Unknown job.")
    return job.view()


@app.get("/api/analyses/{analysis_id}")
def analysis_graph(analysis_id: str):
    return get_analysis(analysis_id).graph


@app.get("/api/metrics", response_class=PlainTextResponse)
def metrics():
    return render_metrics(jobs.pending())


@app.get("/api/github/branches")
def github_branches(repo: str):
    ref = parse_github_url(repo)
    if ref is None:
        raise HTTPException(422, "Expected a https://github.com/owner/repo URL.")
    try:
        return {"repo": ref.slug, "branches": list_branches(ref)}
    except IngestError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@app.get("/api/github/search")
def github_search(q: str):
    try:
        return {"results": search_repos(q)}
    except IngestError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@app.post("/api/chat")
def chat(req: ChatRequest):
    analysis = get_analysis(req.analysis_id)
    if not req.question.strip():
        raise HTTPException(422, "Question cannot be blank.")
    if req.selected_node_id and not any(
        n["id"] == req.selected_node_id for n in analysis.graph["nodes"]
    ):
        raise HTTPException(404, "Unknown selected node.")
    return {
        "analysis_id": analysis.id,
        **ask(
            analysis,
            req.question.strip(),
            req.selected_node_id,
            [turn.model_dump() for turn in req.history],
        ),
    }


@app.get("/api/source")
def source(analysis_id: str, node_id: str, start_line: int | None = None):
    evidence = Evidence(get_analysis(analysis_id))
    if node_id not in evidence.nodes:
        raise HTTPException(404, "Unknown node.")
    node = evidence.nodes[node_id]
    start = node["lineno"] if start_line is None else start_line
    if start < node["lineno"] or start > node["end_lineno"]:
        raise HTTPException(422, "Line must be inside the selected symbol.")
    return evidence.read_source(
        node["file"], start, min(node["end_lineno"], start + 79)
    )


@app.post("/api/explain")
def explain(req: ExplainRequest):
    analysis = get_analysis(req.analysis_id or _last_analysis_id)
    nodes = {n["id"]: n for n in analysis.graph["nodes"]}
    if req.node_id not in nodes:
        raise HTTPException(404, "Unknown node id (analyze a repo first).")
    neighbor_ids = dict.fromkeys(
        e["target"] if e["source"] == req.node_id else e["source"]
        for e in analysis.graph["edges"]
        if req.node_id in (e["source"], e["target"])
    )
    return {
        "node_id": req.node_id,
        **explain_node(
            nodes[req.node_id],
            [nodes[nid] for nid in neighbor_ids if nid in nodes],
            model=configured_model(),
        ),
    }


@app.get("/api/explore")
def explore_node(
    analysis_id: str,
    node_id: str,
    mode: Literal["impact", "flow"] = "impact",
    depth: int = 3,
):
    if not 1 <= depth <= 6:
        raise HTTPException(422, "Depth must be between one and six.")
    analysis = get_analysis(analysis_id)
    try:
        return (
            explore.impact(analysis.graph, node_id, depth)
            if mode == "impact"
            else explore.walk(
                analysis.graph, node_id, direction="outgoing", depth=depth
            )
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/relationship")
def relationship(
    analysis_id: str,
    source_id: str,
    target_id: str,
    relationship: Literal["calls", "imports", "contains"],
):
    analysis = get_analysis(analysis_id)
    edge = next(
        (
            e
            for e in analysis.graph["edges"]
            if e["source"] == source_id
            and e["target"] == target_id
            and e["type"] == relationship
        ),
        None,
    )
    if edge is None:
        raise HTTPException(404, "Unknown relationship.")
    evidence = Evidence(analysis)
    excerpts = [
        evidence.read_source(site["file"], site["lineno"], site["end_lineno"])
        for site in edge.get("evidence", [])[:20]
    ]
    return {
        "edge": edge,
        "excerpts": excerpts,
        "truncated": len(edge.get("evidence", [])) > 20,
    }


@app.get("/api/compare")
def compare_analyses(before_id: str, after_id: str):
    try:
        return explore.compare(get_analysis(before_id), get_analysis(after_id))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/path")
def call_path(analysis_id: str, source_id: str, target_id: str):
    try:
        return Evidence(get_analysis(analysis_id)).find_paths(source_id, target_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/analyses")
def analyses():
    return Store().recent()


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
