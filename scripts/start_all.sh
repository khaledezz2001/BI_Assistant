#!/usr/bin/env bash
# Start the full BI_Assistant stack locally on the RTX 5090:
#   1. vLLM (Qwen 3.5 9B on RTX 5090, port 8000)
#   2. bi-mcp serve (SQL Server MCP server, port 8765)
#   3. bi-ui (Streamlit chat UI, port 8501)
#
# Stop everything cleanly with Ctrl+C.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

mkdir -p "$ROOT_DIR/logs"

VLLM_PID=""
MCP_PID=""
UI_PID=""

cleanup() {
    echo ""
    echo "Stopping BI_Assistant services..."
    for pid in "$UI_PID" "$MCP_PID" "$VLLM_PID"; do
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            kill "$pid" 2>/dev/null || true
        fi
    done
    wait 2>/dev/null || true
    echo "All services stopped."
}
trap cleanup EXIT INT TERM

echo "[1/3] Starting vLLM on RTX 5090 (logs/vllm.log)..."
"$ROOT_DIR/scripts/start_vllm.sh" > "$ROOT_DIR/logs/vllm.log" 2>&1 &
VLLM_PID=$!

echo "      Waiting for vLLM http://127.0.0.1:8000/health ..."
for _ in $(seq 1 120); do
    if ! kill -0 "$VLLM_PID" 2>/dev/null; then
        echo "ERROR: vLLM exited early. Last lines of logs/vllm.log:" >&2
        tail -n 30 "$ROOT_DIR/logs/vllm.log" >&2
        exit 1
    fi
    if curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then
        echo "      vLLM is ready."
        break
    fi
    sleep 2
done

if ! curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then
    echo "ERROR: Timed out waiting for vLLM. Check logs/vllm.log" >&2
    exit 1
fi

echo "[2/3] Starting bi-mcp serve (logs/mcp.log)..."
"$ROOT_DIR/.venv/bin/bi-mcp" serve > "$ROOT_DIR/logs/mcp.log" 2>&1 &
MCP_PID=$!
sleep 2
if ! kill -0 "$MCP_PID" 2>/dev/null; then
    echo "ERROR: bi-mcp exited early. Last lines of logs/mcp.log:" >&2
    tail -n 30 "$ROOT_DIR/logs/mcp.log" >&2
    exit 1
fi

echo "[3/3] Starting bi-ui on http://localhost:8501 (logs/ui.log)..."
"$ROOT_DIR/.venv/bin/bi-ui" --server.port 8501 --server.headless true > "$ROOT_DIR/logs/ui.log" 2>&1 &
UI_PID=$!
sleep 2
if ! kill -0 "$UI_PID" 2>/dev/null; then
    echo "ERROR: bi-ui exited early. Last lines of logs/ui.log:" >&2
    tail -n 30 "$ROOT_DIR/logs/ui.log" >&2
    exit 1
fi

echo ""
echo "BI_Assistant is running:"
echo "  - vLLM (RTX 5090): http://127.0.0.1:8000/v1  (logs/vllm.log)"
echo "  - MCP server:      http://127.0.0.1:8765/mcp (logs/mcp.log)"
echo "  - Streamlit UI:    http://localhost:8501     (logs/ui.log)"
echo "Press Ctrl+C to stop all services."

wait
