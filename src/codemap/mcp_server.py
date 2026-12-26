"""MCP server: lets AI coding tools query the code graph over stdio.

The graph is conservative and incomplete, and a model may read "no callers" as
"safe to delete". So every answer about callers carries a `coverage` note that
counts the calls the parser saw but could not match to a symbol.

Run with `codemap-mcp`. Uses the same analysis code, limits and database as the
web app.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import HTTPException
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from codemap import explore
from codemap.api import get_analysis, run_analysis
from codemap.knowledge import Analysis, Evidence

MAX_RESULTS = 50
MAX_SITES = 5

server = MCPServer(
    "codebase-cartographer",
    instructions=(
        "Static dependency graph for Python repositories. Call analyze_repo first, "
        "then pass its analysis_id to the other tools. An analysis is a snapshot: "
        "analyze again after editing code. Call edges are precise but incomplete. "
        "Read `coverage` in each answer, and never treat a missing caller as proof "
        "that code is unused."
    ),
)

AnalysisId = Annotated[str, Field(description="Returned by analyze_repo.")]
NodeId = Annotated[
    str, Field(description="A symbol id from search_symbols, e.g. pkg.mod.Class.run")
]


def _load(analysis_id: str) -> Analysis:
    try:
        return get_analysis(analysis_id)
    except HTTPException as exc:
        raise ToolError(str(exc.detail)) from exc


def _node(analysis: Analysis, node_id: str) -> dict:
    for node in analysis.graph["nodes"]:
        if node["id"] == node_id:
            return node
    raise ToolError(f"Unknown symbol id: {node_id}. Use search_symbols to find it.")


def _caller_coverage(graph: dict, node: dict) -> dict:
    name = node["name"]
    missed = graph.get("unresolved_names", {}).get(name, 0)
    if missed:
        note = (
            f"{missed} other call(s) to something named '{name}' could not be matched "
            f"to a definition, so callers may be missing. Search the code for "
            f"'{name}(' before changing or removing it."
        )
    else:
        note = (
            "No unmatched calls use this name. Callbacks, getattr, renamed references "
            "and code outside this repository are still not visible."
        )
    failed = graph["stats"]["files_failed"]
    if failed:
        note += f" {failed} file(s) could not be parsed and are not covered."
    return {"possible_missed_callers": missed, "note": note}


@server.tool()
def analyze_repo(
    path: Annotated[
        str,
        Field(description="Absolute local folder, or https://github.com/owner/repo"),
    ],
) -> dict[str, Any]:
    """Build the code graph for a Python repository. Call this before other tools."""
    try:
        graph = run_analysis(path, 42)
    except HTTPException as exc:
        raise ToolError(str(exc.detail)) from exc
    stats = graph["stats"]
    calls = sum(len(e["evidence"]) for e in graph["edges"] if e["type"] == "calls")
    return {
        "analysis_id": graph["analysis_id"],
        "repository": graph["repository_name"],
        "commit": graph.get("source", {}).get("sha"),
        "stats": stats,
        "entrypoints": graph["entrypoints"][:MAX_RESULTS],
        "most_called": graph["overview"]["most_called"],
        "import_cycles": graph["overview"]["import_cycles"],
        "coverage": (
            f"{calls} calls were matched to a definition in this repository and "
            f"{stats['unresolved_calls']} were not. Unmatched calls include builtins "
            "and libraries as well as real gaps."
        ),
    }


@server.tool()
def search_symbols(analysis_id: AnalysisId, query: str) -> dict[str, Any]:
    """Find modules, classes, functions and methods by name, docstring or source text.

    Returns at most eight matches with their ids and locations.
    """
    return Evidence(_load(analysis_id)).search_symbols(query[:500])


@server.tool()
def get_neighbors(
    analysis_id: AnalysisId,
    node_id: NodeId,
    direction: Literal["incoming", "outgoing"] = "incoming",
    relationship: Literal["calls", "imports", "contains"] = "calls",
) -> dict[str, Any]:
    """List direct callers (incoming) or callees (outgoing), with call sites.

    Set relationship to "imports" for modules or "contains" for class members.
    """
    analysis = _load(analysis_id)
    graph = analysis.graph
    node = _node(analysis, node_id)
    nodes = {n["id"]: n for n in graph["nodes"]}
    anchor, other = (
        ("target", "source") if direction == "incoming" else ("source", "target")
    )
    edges = [
        e for e in graph["edges"] if e["type"] == relationship and e[anchor] == node_id
    ]
    result = {
        "neighbors": [
            {
                **Evidence.summary(nodes[e[other]]),
                "sites": [
                    f"{s['file']}:{s['lineno']}" for s in e["evidence"][:MAX_SITES]
                ],
                "site_count": len(e["evidence"]),
            }
            for e in edges[:MAX_RESULTS]
        ],
        "total": len(edges),
        "truncated": len(edges) > MAX_RESULTS,
    }
    if relationship == "calls":
        result["coverage"] = (
            _caller_coverage(graph, node)
            if direction == "incoming"
            else {"note": "Library, builtin and dynamic calls are not listed."}
        )
    return result


@server.tool()
def impact(
    analysis_id: AnalysisId,
    node_id: NodeId,
    depth: Annotated[int, Field(ge=1, le=6)] = 3,
) -> dict[str, Any]:
    """What could break if this symbol changes: callers, importers and related tests."""
    analysis = _load(analysis_id)
    node = _node(analysis, node_id)
    found = explore.impact(analysis.graph, node_id, depth)

    def compact(items: list[dict]) -> list[dict]:
        return [
            {**Evidence.summary(n), "distance": n["distance"]}
            for n in items
            if n["distance"]
        ]

    callers = compact(found["nodes"])
    importers = compact(found["importers"]["nodes"])
    return {
        "callers": callers[:MAX_RESULTS],
        "caller_total": len(callers),
        "importing_modules": importers[:MAX_RESULTS],
        "importer_total": len(importers),
        "related_tests": [Evidence.summary(n) for n in found["related_tests"]],
        "truncated": found["truncated"]
        or found["importers"]["truncated"]
        or max(len(callers), len(importers)) > MAX_RESULTS,
        "coverage": _caller_coverage(analysis.graph, node),
    }


@server.tool()
def find_paths(
    analysis_id: AnalysisId,
    source_id: NodeId,
    target_id: NodeId,
    relationship: Literal["calls", "imports"] = "calls",
) -> dict[str, Any]:
    """Shortest route from one symbol to another, up to eight steps."""
    analysis = _load(analysis_id)
    _node(analysis, source_id)
    _node(analysis, target_id)
    found = Evidence(analysis).find_paths(source_id, target_id, relationship)
    if not found["path"]:
        return {"path": [], "note": found["note"] + " A route may still exist."}
    return {"path": [n["node"] for n in found["nodes"]]}


def main() -> None:
    server.run()


if __name__ == "__main__":
    main()
