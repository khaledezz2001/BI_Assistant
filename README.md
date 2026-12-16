# BI Assistant (PoC)

Natural-language BI assistant over the MIS `rpt` schema (Microsoft SQL Server), powered by a
self-hosted open-source LLM (Qwen on vLLM) through a **custom SQL MCP server**.

**Status:** Phase 1 (SQL MCP server) and Phase 2 (Qwen 3.5 9B orchestrator + Word/PDF briefings) are implemented and tested.
Next: evaluation harness (Phase 3) and optional Chainlit web UI.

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

---

## Phase 2: Qwen 3.5 9B (vLLM) + Orchestrator + Word/PDF Briefings

### 1. Install and start vLLM with Qwen 3.5 9B (Ubuntu GPU server)
vLLM runs in its own dedicated virtual environment (`.venv_vllm/`, git-ignored) so its pinned PyTorch/CUDA dependencies stay isolated from `.venv` and independent of any other project:
```bash
python3.12 -m venv .venv_vllm
.venv_vllm/bin/pip install -r requirements-server.txt
```
Then start the server with `scripts/start_vllm.sh`. It uses `.venv_vllm/bin/vllm` (override with `VLLM_BIN`), automatically creates a dedicated symlink `models/Qwen3.5-9B -> /home/khaled/shared/models/Qwen3.5-9B` inside this repo (override with `SHARED_MODEL` / `MODEL_LINK`), and serves `qwen3.5-9b` on `http://127.0.0.1:8000/v1` with tool calling enabled:
```bash
chmod +x scripts/start_vllm.sh
./scripts/start_vllm.sh
```

### 2. Switch between Local vLLM and RunPod
Configure both backends in `.env` (see `.env.example`):
- Set `LLM_PROVIDER=local` (uses `LOCAL_LLM_BASE_URL`, `LOCAL_LLM_API_KEY`, `LOCAL_LLM_MODEL`) or `LLM_PROVIDER=runpod` (uses `RUNPOD_ENDPOINT_ID` or `RUNPOD_BASE_URL`, `RUNPOD_API_KEY`, `RUNPOD_MODEL`).
- Or switch per command with `--provider` / `-p`:
```bash
bi-agent check-llm --provider local
bi-agent check-llm --provider runpod
bi-agent ask --provider runpod "How many open tasks are overdue right now?"
bi-agent chat --provider local
```
If `check-llm` fails to return a structured tool call, make sure vLLM has `ENABLE_AUTO_TOOL_CHOICE=true` and `TOOL_CALL_PARSER=qwen3_coder` (for Qwen 3.5).

### 3. Ask ad-hoc questions or generate Word/PDF briefings
Make sure `bi-mcp serve` is running (Terminal 1) and `./scripts/start_vllm.sh` is running (Terminal 2), then in Terminal 3:
```bash
# Single ad-hoc question
bi-agent ask "How many open tasks are overdue right now?"

# Executive client briefing (renders Word .docx + PDF via LibreOffice into reports_out/)
bi-agent brief "Client Name"
bi-agent brief --client-id 1234 --format docx,pdf

# Interactive chat (supports /brief <client name> inside chat)
bi-agent chat
```
*(For PDF conversion on Ubuntu, install LibreOffice headless: `sudo apt-get install -y libreoffice-writer-nogui`. If LibreOffice is absent, `.docx` is still generated cleanly.)*

### 4. Streamlit web UI (or start everything together on RTX 5090)
To launch the full local stack (vLLM on the RTX 5090 + `bi-mcp serve` + `bi-ui`) with one command:
```bash
./scripts/start_all.sh
```
Or run `bi-ui` manually with `bi-mcp serve` and the LLM already running:
```bash
pip install -r requirements.txt && pip install --no-deps -e .   # first time only (adds streamlit)
bi-ui                      # opens http://localhost:8501
```
A single chat page: ask anything (including "create a briefing for <client>"); tool calls show as small pills above each answer. The backend (local or RunPod) is chosen by `LLM_PROVIDER` in `.env`.

> [!NOTE]
> The MCP endpoint has no authentication in this PoC. Bind it to `127.0.0.1`, or to an internal interface behind a firewall.

---

## Tests
```powershell
uv run pytest -q
```
82 tests covering:
- **SQL guard attack cases:** DML/DDL, multi-statement, staging/config/sys schemas, cross-DB, OPENROWSET, xp_cmdshell, WAITFOR and more.
- **Catalog import and business tools.**
- **End-to-end MCP tests:** a real MCP client against the server in-process, with a fake DB.
- **Orchestrator & Report tests:** multi-step tool loop, SQL error self-correction, deterministic briefing pipeline, and `.docx` generation.

## Layout
```
src/
  bi_mcp/            MCP server, sql_guard, pyodbc executor, catalog, business_tools, CLI
  bi_agent/          Qwen-MCP orchestrator, prompts, config, CLI (bi-agent)
  bi_reports/        Executive Word (.docx) + PDF briefing renderer
catalog/             views.yaml, business_tools.example.yaml
db/metadata/         export_metadata.sql (+ your CSV)
scripts/             smoke_client.py, start_vllm.sh, start_all.sh
requirements-server.txt  dedicated vLLM server dependency (.venv_vllm)
tests/
```
