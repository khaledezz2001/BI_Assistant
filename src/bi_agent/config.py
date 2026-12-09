"""Agent & vLLM configuration loaded from environment / .env."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    return value if value not in (None, "") else default


def _bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _resolve(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p


@dataclass(frozen=True)
class AgentSettings:
    mcp_url: str = "http://127.0.0.1:8765/mcp"
    llm_provider: str = "local"
    llm_base_url: str = "http://127.0.0.1:8000/v1"
    llm_api_key: str = field(default="EMPTY", repr=False)
    llm_model: str = "qwen3.5-9b"
    llm_temperature: float = 0.1
    llm_max_tokens: int = 2048
    llm_enable_thinking: bool = False
    agent_max_steps: int = 8
    reports_out_dir: Path = PROJECT_ROOT / "reports_out"


VALID_PROVIDERS = ("local", "runpod")


def load_agent_settings(
    env_file: str | Path | None = None,
    provider: str | None = None,
) -> AgentSettings:
    load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)

    active = (provider or _env("LLM_PROVIDER", "local") or "local").strip().lower()
    if active not in VALID_PROVIDERS:
        raise ValueError(f"Unsupported LLM_PROVIDER {active!r}. Choose one of: {', '.join(VALID_PROVIDERS)}.")

    if active == "runpod":
        base_url = _env("RUNPOD_BASE_URL")
        if not base_url:
            endpoint_id = _env("RUNPOD_ENDPOINT_ID")
            if endpoint_id:
                base_url = f"https://api.runpod.ai/v2/{endpoint_id}/openai/v1"
            else:
                base_url = _env("LLM_BASE_URL")
        if not base_url:
            raise ValueError(
                "RunPod provider selected, but neither RUNPOD_ENDPOINT_ID nor RUNPOD_BASE_URL is set."
            )
        api_key = _env("RUNPOD_API_KEY") or _env("LLM_API_KEY") or ""
        if not api_key or api_key == "EMPTY":
            raise ValueError("RunPod provider selected, but RUNPOD_API_KEY is not set.")
        model = _env("RUNPOD_MODEL") or _env("LLM_MODEL", "qwen3.5-9b") or "qwen3.5-9b"
    else:
        base_url = _env("LOCAL_LLM_BASE_URL") or _env("LLM_BASE_URL", "http://127.0.0.1:8000/v1") or "http://127.0.0.1:8000/v1"
        api_key = _env("LOCAL_LLM_API_KEY") or _env("LLM_API_KEY", "EMPTY") or "EMPTY"
        model = _env("LOCAL_LLM_MODEL") or _env("LLM_MODEL", "qwen3.5-9b") or "qwen3.5-9b"

    return AgentSettings(
        mcp_url=_env("MCP_URL", "http://127.0.0.1:8765/mcp") or "http://127.0.0.1:8765/mcp",
        llm_provider=active,
        llm_base_url=base_url,
        llm_api_key=api_key,
        llm_model=model,
        llm_temperature=float(_env("LLM_TEMPERATURE", "0.1") or "0.1"),
        llm_max_tokens=int(_env("LLM_MAX_TOKENS", "2048") or "2048"),
        llm_enable_thinking=_bool("LLM_ENABLE_THINKING", False),
        agent_max_steps=int(_env("AGENT_MAX_STEPS", "8") or "8"),
        reports_out_dir=_resolve(_env("REPORTS_OUT_DIR", "reports_out") or "reports_out"),
    )
