# BI Assistant (PoC)

Natural-language BI assistant over the MIS `rpt` schema (Microsoft SQL Server), powered by a
self-hosted open-source LLM (Qwen on vLLM) through a **custom SQL MCP server**.

**Status:** Phase 1, the MCP server, is implemented and tested.
Next: orchestrator (Qwen + MCP), then Word/PDF reports, then evaluation.

---

## Architecture (phase 1)

```
LLM / MCP client ──MCP (Streamable HTTP)──► bi-mcp server ──pyodbc (read-only login)──► SQL Server · rpt.*
                                              │
                                              ├─ SQL guard (sqlglot, T-SQL): 1 SELECT, rpt-only, no DML/DDL/EXEC
                                              ├─ catalog/views.yaml           (model-facing schema docs)
                                              ├─ catalog/business_tools.yaml  (client search + briefing config)
                                              └─ logs/audit.jsonl             (every tool call)
```

### MCP tools (all read-only)

| Tool | Purpose | LLM writes SQL? |
|---|---|---|
| `list_views` | Views + one-line descriptions | no |
| `describe_view(view_name)` | Columns, types, nullability, meanings, business rules, example questions | no |
| `run_query(sql, max_rows≤200)` | One guarded T-SQL SELECT; returns rows + `total_rows` + `truncated` | **yes (guarded)** |
| `search_client(name)` | Fuzzy client lookup (typos OK) → candidate ids | no |
| `get_client_briefing(client_id)` | All briefing sections in one call (KPIs + top rows, status per section) | no |

### Security layers
1. **Database:** the `mis_ai_reader` login has `SELECT` on schema `rpt` only (see `db/security.sql`, phase 2).
2. **SQL guard:** single statement; SELECT/UNION/CTE only; no `INTO`, DML/DDL, `EXEC`, `OPENROWSET`/`OPENQUERY`, `xp_`/`sp_`, `WAITFOR`; every table must be `rpt.<View>`; unknown views rejected.
3. **Execution:** read-only connection (`ApplicationIntent=ReadOnly`), every call rolled back, per-query timeout, row cap.
4. **Business tools:** the client id is always a bound parameter. Identifiers are validated, and generated SQL also passes the guard.
5. **Audit:** every call is logged to `logs/audit.jsonl`.

---

## Setup

```powershell
uv sync                      # creates .venv with Python 3.12 + deps
copy .env.example .env       # then edit connection settings
```
Or with `pip` (e.g. on the Ubuntu server):
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pip install --no-deps -e .
cp .env.example .env
```
Requires **ODBC Driver 18 for SQL Server** (Windows: installed; Ubuntu: `msodbcsql18` package).

### 1. Import the real view structure
1. Run `db/metadata/export_metadata.sql` against the MIS DB, then save the result as CSV with headers to `db/metadata/rpt_metadata.csv`.
2. Import it:
   ```powershell
   uv run bi-mcp import-metadata db/metadata/rpt_metadata.csv
   ```
3. Then add `description`, `grain`, column descriptions, `business_rules` and `example_questions` in `catalog/views.yaml`. This is what makes a 9B model accurate. Re-importing keeps your text.

### 2. Configure the briefing
Copy `catalog/business_tools.example.yaml` to `catalog/business_tools.yaml` and set the real view and column names.

### 3. Self-test the connection and permissions
```powershell
uv run bi-mcp check
```
The self-test checks:
- connectivity
- that every catalog view is readable
- that **nothing outside `rpt` is visible**
- that CREATE/DELETE are denied
- that `business_tools.yaml` matches the catalog

### 4. Run the server
```powershell
uv run bi-mcp serve          # http://MCP_HOST:MCP_PORT/mcp   (MCP_TRANSPORT=stdio also supported)
```

### 5. Smoke-test from a client
```powershell
uv run python scripts/smoke_client.py --url http://127.0.0.1:8765/mcp `
    --view StatementAccount --sql "SELECT COUNT(*) AS n FROM rpt.Task" --client "acme"
```

> [!NOTE]
> The MCP endpoint has no authentication in this PoC. Bind it to `127.0.0.1`, or to an internal interface behind a firewall.

---

## Tests
```powershell
uv run pytest -q
```
76 tests in three areas:
- **SQL guard attack cases:** DML/DDL, multi-statement, staging/config/sys schemas, cross-DB, OPENROWSET, xp_cmdshell, WAITFOR and more.
- **Catalog import and business tools.**
- **End-to-end MCP tests:** a real MCP client against the server in-process, with a fake DB.

## Layout
```
src/bi_mcp/
  server.py          MCP server + tools
  sql_guard.py       T-SQL validation
  db.py              pyodbc executor (read-only, row cap, timeout)
  catalog.py         views.yaml model + metadata CSV import
  business_tools.py  search_client / get_client_briefing
  audit.py           JSONL audit log
  cli.py             bi-mcp serve | check | import-metadata
catalog/             views.yaml, business_tools.example.yaml
db/metadata/         export_metadata.sql (+ your CSV)
scripts/             smoke_client.py
tests/
```
