#!/usr/bin/env bash
# Start vLLM serving Qwen 3.5 9B for BI_Assistant with tool calling enabled.
# Uses a dedicated symlink inside BI_Assistant/models/Qwen3.5-9B pointing to
# /home/khaled/shared/models/Qwen3.5-9B (independent of any other project).

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SHARED_MODEL="${SHARED_MODEL:-/home/khaled/shared/models/Qwen3.5-9B}"
MODEL_LINK="${MODEL_LINK:-$ROOT_DIR/models/Qwen3.5-9B}"
VLLM_BIN="${VLLM_BIN:-$ROOT_DIR/.venv_vllm/bin/vllm}"

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-qwen3.5-9b}"
TOOL_CALL_PARSER="${TOOL_CALL_PARSER:-qwen3_coder}"
REASONING_PARSER="${REASONING_PARSER:-qwen3}"

mkdir -p "$(dirname "$MODEL_LINK")"
if [ ! -e "$MODEL_LINK" ]; then
    if [ ! -d "$SHARED_MODEL" ]; then
        echo "ERROR: shared model directory not found: $SHARED_MODEL" >&2
        exit 1
    fi
    ln -s "$SHARED_MODEL" "$MODEL_LINK"
    echo "Created symlink: $MODEL_LINK -> $SHARED_MODEL"
fi

if [ ! -x "$VLLM_BIN" ]; then
    VLLM_BIN="$(command -v vllm || true)"
    if [ -z "$VLLM_BIN" ]; then
        echo "ERROR: vllm binary not found. Create $ROOT_DIR/.venv_vllm with:" >&2
        echo "  python3.12 -m venv $ROOT_DIR/.venv_vllm && $ROOT_DIR/.venv_vllm/bin/pip install -r $ROOT_DIR/requirements-server.txt" >&2
        echo "Or set VLLM_BIN=/path/to/vllm" >&2
        exit 1
    fi
fi

export CUDA_DEVICE_ORDER="${CUDA_DEVICE_ORDER:-PCI_BUS_ID}"
export VLLM_USE_FLASHINFER_SAMPLER="${VLLM_USE_FLASHINFER_SAMPLER:-0}"
if [ -z "${CUDA_VISIBLE_DEVICES:-}" ]; then
    GPU_MATCH=""
    if command -v nvidia-smi >/dev/null 2>&1; then
        GPU_MATCH="$(nvidia-smi --query-gpu=index,name --format=csv,noheader 2>/dev/null | awk -F',' '/RTX 5090/{gsub(/ /,"",$1); print $1; exit}')"
    fi
    CUDA_VISIBLE_DEVICES="${GPU_MATCH:-0}"
fi
export CUDA_VISIBLE_DEVICES

GPU_NAME="$(nvidia-smi --id="$CUDA_VISIBLE_DEVICES" --query-gpu=name --format=csv,noheader 2>/dev/null | head -n 1 || echo "GPU $CUDA_VISIBLE_DEVICES")"
echo "Starting vLLM ($SERVED_MODEL_NAME) on http://$HOST:$PORT/v1 using $MODEL_LINK (CUDA_VISIBLE_DEVICES=$CUDA_VISIBLE_DEVICES: $GPU_NAME) ..."
exec "$VLLM_BIN" serve "$MODEL_LINK" \
    --served-model-name "$SERVED_MODEL_NAME" \
    --dtype bfloat16 \
    --max-model-len 40960 \
    --gpu-memory-utilization 0.90 \
    --enable-prefix-caching \
    --enable-auto-tool-choice \
    --tool-call-parser "$TOOL_CALL_PARSER" \
    --reasoning-parser "$REASONING_PARSER" \
    --default-chat-template-kwargs '{"enable_thinking": false}' \
    --host "$HOST" \
    --port "$PORT"
