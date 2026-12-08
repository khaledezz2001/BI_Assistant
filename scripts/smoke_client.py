"""Smoke-test a running MCP server over Streamable HTTP.

    uv run python scripts/smoke_client.py                       # http://127.0.0.1:8765/mcp
    uv run python scripts/smoke_client.py --url http://host:8765/mcp
    uv run python scripts/smoke_client.py --sql "SELECT COUNT(*) AS n FROM rpt.Task"
    uv run python scripts/smoke_client.py --client "acme"
"""

import argparse
import asyncio
import json

from mcp import Client


def show(title: str, result) -> None:
    print(f"\n=== {title} {'(ERROR)' if result.is_error else ''}")
    data = result.structured_content
    if data is None:
        print(" ".join(getattr(c, "text", "") for c in result.content))
    else:
        print(json.dumps(data, indent=2, default=str)[:3000])


async def main(args) -> None:
    async with Client(args.url) as client:
        info = client.server_info
        print(f"Connected to {info.name if info else '?'} {info.version if info else ''}")
        tools = (await client.list_tools()).tools
        print("Tools:", ", ".join(t.name for t in tools))

        show("list_views", await client.call_tool("list_views", {}))
        show("guard test: DELETE must be rejected",
             await client.call_tool("run_query", {"sql": "DELETE FROM rpt.Task"}))
        show("guard test: staging must be rejected",
             await client.call_tool("run_query", {"sql": "SELECT * FROM stg.Anything"}))
        if args.view:
            show(f"describe_view {args.view}", await client.call_tool("describe_view", {"view_name": args.view}))
        if args.sql:
            show("run_query", await client.call_tool("run_query", {"sql": args.sql, "max_rows": 20}))
        if args.client:
            r = await client.call_tool("search_client", {"name": args.client})
            show("search_client", r)
            cands = (r.structured_content or {}).get("candidates") or []
            if cands:
                show("get_client_briefing",
                     await client.call_tool("get_client_briefing", {"client_id": cands[0]["client_id"]}))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:8765/mcp")
    p.add_argument("--view")
    p.add_argument("--sql")
    p.add_argument("--client")
    asyncio.run(main(p.parse_args()))
