"""Custom SQL MCP server for the MIS reports layer.

NOTE: no `from __future__ import annotations` here - the MCP SDK evaluates tool
signatures at registration time, and some annotations reference local values.
"""

import logging
import time
from typing import Annotated, Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .audit import AuditLog
from .business_tools import BusinessConfig, BusinessTools
from .catalog import Catalog
from .config import Settings, load_settings
from .db import DatabaseError, Executor, MssqlExecutor
from .sql_guard import SqlGuardError, validate_sql

log = logging.getLogger("bi_mcp")
logging.getLogger("sqlglot").setLevel(logging.ERROR)

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

INSTRUCTIONS = """\
You are connected to the company MIS reporting database (Microsoft SQL Server, T-SQL dialect).
Only views in the `{schema}` schema are visible. Access is strictly read-only.

How to work:
1. Client questions / meeting briefings: call `search_client`, confirm the right client, then `get_client_briefing`.
2. Company-wide lists (overdue tasks, highest overdue debt, old quotes): call `get_report`.
3. Other questions: call `list_views`, then `describe_view` for the views you need, then `run_query`.
4. Always write T-SQL with two-part names, e.g. SELECT TOP 20 ... FROM {schema}.ViewName.
   Prefer aggregates (SUM, COUNT, GROUP BY) over pulling raw rows.
5. If `run_query` returns an error, read the message, fix the SQL and retry (max 2 retries).
6. Never invent numbers. Every figure in your answer must come from a tool result.
   If results are truncated, say so.
"""


def build_server(
    settings: Settings | None = None,
    executor: Executor | None = None,
    catalog: Catalog | None = None,
    business: BusinessConfig | None = None,
) -> MCPServer:
    settings = settings or load_settings()
    executor = executor or MssqlExecutor(settings)
    catalog = catalog if catalog is not None else Catalog.load(settings.catalog_path)
    business = business if business is not None else BusinessConfig.load(settings.business_tools_path)
    schema = settings.allowed_schema
    audit = AuditLog(settings.audit_log_path)
    biz = BusinessTools(business, executor, schema)

    for problem in business.validate(catalog):
        log.warning("business_tools.yaml: %s", problem)

    mcp = MCPServer(
        name="mis-sql",
        title="MIS Reports SQL Server",
        version="0.1.0",
        instructions=INSTRUCTIONS.format(schema=schema),
    )

    # ------------------------------------------------------------------ catalog tools

    @mcp.tool(annotations=READ_ONLY)
    async def list_views() -> dict[str, Any]:
        """List all report views available for querying, with a one-line description of each.
        Call this first when you do not know which view holds the data you need."""
        audit.write("list_views")
        if not catalog.views:
            raise ToolError("The view catalog is empty. The administrator must import the view metadata.")
        return {
            "schema": schema,
            "views": [v.summary(schema) for v in sorted(catalog.views.values(), key=lambda v: v.name.lower())],
        }

    @mcp.tool(annotations=READ_ONLY)
    async def describe_view(
        view_name: Annotated[str, Field(description="View name, e.g. 'StatementAccount' or 'rpt.StatementAccount'")],
    ) -> dict[str, Any]:
        """Get the columns (name, SQL type, nullability, meaning), business rules and example
        questions for one report view. Call this before writing SQL against a view."""
        audit.write("describe_view", view_name=view_name)
        view = catalog.get(view_name)
        if view is None:
            raise ToolError(f"Unknown view '{view_name}'. Available views: {', '.join(sorted(catalog.names()))}")
        return view.detail(schema)

    # ------------------------------------------------------------------ SQL tool

    @mcp.tool(annotations=READ_ONLY)
    async def run_query(
        sql: Annotated[str, Field(description=f"A single read-only T-SQL SELECT using two-part names ({schema}.ViewName).")],
        max_rows: Annotated[int, Field(ge=1, le=settings.max_rows, description="Max rows to return.")] = 50,
    ) -> dict[str, Any]:
        """Run ONE read-only T-SQL SELECT against the report views and return the results.
        Use TOP / aggregates to keep results small. Returns columns, rows, total_rows and
        a 'truncated' flag. On error, returns a message explaining what to fix."""
        start = time.perf_counter()
        try:
            guarded = validate_sql(sql, schema)
        except SqlGuardError as e:
            audit.write("run_query", sql=sql, status="rejected", error=str(e))
            raise ToolError(f"Query rejected: {e}") from e

        unknown = [t for t in guarded.tables if catalog.views and catalog.get(t) is None]
        if unknown:
            msg = f"Unknown view(s): {', '.join(unknown)}. Available: {', '.join(sorted(catalog.names()))}"
            audit.write("run_query", sql=sql, status="rejected", error=msg)
            raise ToolError(msg)

        try:
            result = await anyio.to_thread.run_sync(lambda: executor.execute(guarded.sql, (), max_rows))
        except DatabaseError as e:
            audit.write("run_query", sql=sql, status="db_error", error=str(e),
                        ms=int((time.perf_counter() - start) * 1000))
            raise ToolError(f"Database error: {e}") from e

        audit.write("run_query", sql=sql, status="ok", tables=guarded.tables,
                    total_rows=result.total_rows, ms=result.elapsed_ms)
        out = result.as_dict()
        if result.truncated:
            out["note"] = (
                f"Only {len(result.rows)} of {result.total_rows}{'+' if result.total_is_lower_bound else ''} rows "
                "returned. Use aggregates or filters for complete answers."
            )
        return out

    # ------------------------------------------------------------------ business tools

    @mcp.tool(annotations=READ_ONLY)
    async def search_client(
        name: Annotated[str, Field(description="Client name as the user wrote it (typos are OK) or a client id.")],
        limit: Annotated[int, Field(ge=1, le=10)] = 5,
    ) -> dict[str, Any]:
        """Find a client by (fuzzy) name. Returns candidate client_ids with match scores,
        and best_match when one client is clearly meant.
        Always use this before get_client_briefing."""
        try:
            result = await anyio.to_thread.run_sync(lambda: biz.search_client(name, limit))
        except (DatabaseError, SqlGuardError) as e:
            audit.write("search_client", name=name, status="error", error=str(e))
            raise ToolError(str(e)) from e
        audit.write("search_client", name=name, candidates=len(result.get("candidates", [])))
        return result

    @mcp.tool(annotations=READ_ONLY)
    async def get_client_briefing(
        client_id: Annotated[str, Field(description="client_id returned by search_client")],
    ) -> dict[str, Any]:
        """Collect everything needed for a pre-meeting client briefing in one call:
        client overview, shareholders and beneficial owners, officers, share capital, licences,
        visas, sales and billing by service, outstanding debt / overdue payments, open quotations,
        active tasks, upcoming renewals, unbilled work and points to raise. Each section has a status (ok / empty / not_available / error),
        KPIs and the top rows. Write the briefing only from these numbers."""
        try:
            result = await anyio.to_thread.run_sync(lambda: biz.get_client_briefing(client_id))
        except (DatabaseError, SqlGuardError) as e:
            audit.write("get_client_briefing", client_id=client_id, status="error", error=str(e))
            raise ToolError(str(e)) from e
        audit.write("get_client_briefing", client_id=client_id, status=result.get("status"))
        return result

    if business.reports:
        choices = "; ".join(f"{r.key}: {r.description or r.title}" for r in business.reports)

        @mcp.tool(annotations=READ_ONLY)
        async def get_report(
            report: Annotated[str, Field(description=f"One of: {choices}")],
            min_days: Annotated[int | None, Field(ge=0, description="Only items older or later than this many days. Leave empty for the default.")] = None,
            limit: Annotated[int | None, Field(ge=1, le=100, description="Leave empty unless the user asks for a number of rows.")] = None,
        ) -> dict[str, Any]:
            """Company-wide lists with verified totals: overdue tasks, clients with the highest
            overdue debt, old open quotes. Use this instead of writing SQL for these questions."""
            try:
                result = await anyio.to_thread.run_sync(lambda: biz.get_report(report, min_days, limit))
            except (DatabaseError, SqlGuardError) as e:
                audit.write("get_report", report=report, status="error", error=str(e))
                raise ToolError(str(e)) from e
            audit.write("get_report", report=report, min_days=min_days, status=result.get("status"))
            return result

    return mcp


def serve(settings: Settings | None = None) -> None:
    settings = settings or load_settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = build_server(settings)
    if settings.mcp_transport == "stdio":
        server.run("stdio")
    else:
        log.info("MCP server on http://%s:%s/mcp", settings.mcp_host, settings.mcp_port)
        server.run("streamable-http", host=settings.mcp_host, port=settings.mcp_port)
