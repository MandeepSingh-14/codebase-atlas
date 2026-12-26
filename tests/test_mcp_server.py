"""Drives the MCP server through a real client session."""

import asyncio

from mcp import Client

from codemap.mcp_server import server


def test_tools_answer_and_flag_missed_callers(tmp_path):
    (tmp_path / "core.py").write_text(
        "class Job:\n    def run(self):\n        return 1\n"
    )
    (tmp_path / "app.py").write_text(
        "from core import Job\n\ndef main(jobs):\n    Job()\n    jobs[0].run()\n"
    )

    async def session():
        async with Client(server) as client:

            async def call(name, **arguments):
                result = await client.call_tool(name, arguments)
                return result.is_error, result.structured_content

            _, repo = await call("analyze_repo", path=str(tmp_path))
            aid = repo["analysis_id"]
            _, callers = await call(
                "get_neighbors", analysis_id=aid, node_id="core.Job"
            )
            assert [n["id"] for n in callers["neighbors"]] == ["app.main"]
            assert callers["neighbors"][0]["sites"] == ["app.py:4"]

            # jobs[0].run() cannot be resolved: report the gap, not "unused".
            _, hit = await call("impact", analysis_id=aid, node_id="core.Job.run")
            assert hit["callers"] == []
            assert hit["coverage"]["possible_missed_callers"] == 1

            failed, _ = await call("impact", analysis_id="nope", node_id="x")
            assert failed

    asyncio.run(session())
