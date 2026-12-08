"""End-to-end tests of the MCP server through a real MCP client (in-process)."""

from __future__ import annotations

import json

import pytest
from mcp import Client

from bi_mcp.server import build_server


def payload(result):
    """Structured tool output (falls back to parsing the text content)."""
    data = getattr(result, "structured_content", None)
    if data is None:
        data = json.loads(result.content[0].text)
    return data.get("result", data) if isinstance(data, dict) and set(data) == {"result"} else data


def text(result) -> str:
    return " ".join(getattr(c, "text", "") for c in result.content)


@pytest.fixture
def server(settings, executor, catalog, business):
    return build_server(settings, executor=executor, catalog=catalog, business=business)


async def test_tools_are_listed_and_read_only(server):
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
        names = {t.name for t in tools}
        assert names == {"list_views", "describe_view", "run_query", "search_client", "get_client_briefing"}
        for t in tools:
            assert t.annotations.read_only_hint is True
            assert t.description


async def test_list_and_describe_views(server):
    async with Client(server) as client:
        r = payload(await client.call_tool("list_views", {}))
        assert [v["view"] for v in r["views"]] == ["rpt.StatementAccount", "rpt.Task"]

        d = payload(await client.call_tool("describe_view", {"view_name": "rpt.StatementAccount"}))
        assert d["columns"][0] == {"name": "CustomerNo", "type": "nvarchar(20)", "nullable": False,
                                   "description": "Customer id"}
        assert d["business_rules"]

        bad = await client.call_tool("describe_view", {"view_name": "stg.Units"})
        assert bad.is_error and "Unknown view" in text(bad)


async def test_run_query_ok(server, executor):
    executor.on(r"SUM\(RemainingAmount\)", ["total"], [[1500.5]])
    async with Client(server) as client:
        r = payload(await client.call_tool("run_query", {"sql": "SELECT SUM(RemainingAmount) AS total FROM rpt.StatementAccount"}))
        assert r["rows"] == [[1500.5]] and r["truncated"] is False


async def test_run_query_truncation_note(server, executor):
    executor.on(r"FROM rpt\.Task", ["TaskId"], [[i] for i in range(300)])
    async with Client(server) as client:
        r = payload(await client.call_tool("run_query", {"sql": "SELECT TaskId FROM rpt.Task", "max_rows": 10}))
        assert r["rows_returned"] == 10 and r["truncated"] is True and "note" in r


@pytest.mark.parametrize("sql,expect", [
    ("DELETE FROM rpt.Task", "Query rejected"),
    ("SELECT * FROM stg.Units", "Query rejected"),
    ("SELECT 1; DROP TABLE x", "Query rejected"),
    ("SELECT * FROM rpt.NotAView", "Unknown view"),
])
async def test_run_query_rejections_never_reach_db(server, executor, sql, expect):
    async with Client(server) as client:
        r = await client.call_tool("run_query", {"sql": sql})
        assert r.is_error and expect in text(r)
    assert executor.calls == []


async def test_run_query_db_error_is_reported_to_model(server, executor):
    executor.on_error(r"BadColumn", "[42S22] Invalid column name 'BadColumn'.")
    async with Client(server) as client:
        r = await client.call_tool("run_query", {"sql": "SELECT BadColumn FROM rpt.Task"})
        assert r.is_error and "Invalid column name" in text(r)


async def test_max_rows_limit_enforced_by_schema(server):
    async with Client(server) as client:
        r = await client.call_tool("run_query", {"sql": "SELECT 1 FROM rpt.Task", "max_rows": 100000})
        assert r.is_error


async def test_search_client_fuzzy(server):
    async with Client(server) as client:
        r = payload(await client.call_tool("search_client", {"name": "acme trading"}))
        assert r["candidates"][0]["client_id"] == "C001"
        r = payload(await client.call_tool("search_client", {"name": "Nile Logistcs"}))  # typo
        assert r["candidates"][0]["client_id"] == "C002"
        r = payload(await client.call_tool("search_client", {"name": "C003"}))  # exact id
        assert r["candidates"][0] == {"client_id": "C003", "client_name": "Delta Foods Co", "score": 100}


async def test_briefing(server, executor):
    async with Client(server) as client:
        r = payload(await client.call_tool("get_client_briefing", {"client_id": "C001"}))
    assert r["status"] == "ok" and r["client"]["client_name"] == "ACME Trading LLC"
    s = {x["key"]: x for x in r["sections"]}
    assert s["debt"]["status"] == "ok"
    assert s["debt"]["kpis"]["total_outstanding"] == 1500.5
    assert s["debt"]["rows"][0]["DocumentNo"] == "INV-1"
    assert s["quotations"]["status"] == "not_available"
    assert s["tasks"]["status"] == "empty"
    # client id is always a bound parameter, never inlined
    for sql, params in executor.calls:
        assert "C001" not in sql
    assert any(params == ("C001",) for _, params in executor.calls)


async def test_briefing_unknown_client(server):
    async with Client(server) as client:
        r = payload(await client.call_tool("get_client_briefing", {"client_id": "X999"}))
    assert r["status"] == "client_not_found"


async def test_audit_log_written(server, settings):
    async with Client(server) as client:
        await client.call_tool("run_query", {"sql": "DELETE FROM rpt.Task"})
    lines = [json.loads(line) for line in settings.audit_log_path.read_text().splitlines()]
    assert lines[-1]["tool"] == "run_query" and lines[-1]["status"] == "rejected"
