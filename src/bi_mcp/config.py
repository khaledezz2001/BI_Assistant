"""Runtime configuration loaded from environment variables / .env file."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    return value if value not in (None, "") else default


def _resolve(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p


@dataclass(frozen=True)
class Settings:
    # SQL Server
    mssql_host: str = "localhost"
    mssql_port: int = 1433
    mssql_database: str = "MIS"
    mssql_user: str = "mis_ai_reader"
    mssql_password: str = field(default="", repr=False)
    mssql_driver: str = "ODBC Driver 18 for SQL Server"
    mssql_encrypt: str = "yes"
    mssql_trust_server_cert: str = "yes"

    # Guard rails
    allowed_schema: str = "rpt"
    max_rows: int = 200
    count_scan_limit: int = 100_000
    query_timeout: int = 15

    # Files
    catalog_path: Path = PROJECT_ROOT / "catalog" / "views.yaml"
    business_tools_path: Path = PROJECT_ROOT / "catalog" / "business_tools.yaml"
    audit_log_path: Path = PROJECT_ROOT / "logs" / "audit.jsonl"

    # MCP transport
    mcp_transport: str = "streamable-http"
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8765

    def connection_string(self) -> str:
        return (
            f"DRIVER={{{self.mssql_driver}}};"
            f"SERVER={self.mssql_host},{self.mssql_port};"
            f"DATABASE={self.mssql_database};"
            f"UID={self.mssql_user};PWD={self.mssql_password};"
            f"Encrypt={self.mssql_encrypt};"
            f"TrustServerCertificate={self.mssql_trust_server_cert};"
            "ApplicationIntent=ReadOnly;"
        )


def load_settings(env_file: str | Path | None = None) -> Settings:
    load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)
    return Settings(
        mssql_host=_env("MSSQL_HOST", "localhost"),
        mssql_port=int(_env("MSSQL_PORT", "1433")),
        mssql_database=_env("MSSQL_DATABASE", "MIS"),
        mssql_user=_env("MSSQL_USER", "mis_ai_reader"),
        mssql_password=_env("MSSQL_PASSWORD", ""),
        mssql_driver=_env("MSSQL_DRIVER", "ODBC Driver 18 for SQL Server"),
        mssql_encrypt=_env("MSSQL_ENCRYPT", "yes"),
        mssql_trust_server_cert=_env("MSSQL_TRUST_SERVER_CERT", "yes"),
        allowed_schema=_env("ALLOWED_SCHEMA", "rpt"),
        max_rows=int(_env("MAX_ROWS", "200")),
        count_scan_limit=int(_env("COUNT_SCAN_LIMIT", "100000")),
        query_timeout=int(_env("QUERY_TIMEOUT", "15")),
        catalog_path=_resolve(_env("CATALOG_PATH", "catalog/views.yaml")),
        business_tools_path=_resolve(_env("BUSINESS_TOOLS_PATH", "catalog/business_tools.yaml")),
        audit_log_path=_resolve(_env("AUDIT_LOG_PATH", "logs/audit.jsonl")),
        mcp_transport=_env("MCP_TRANSPORT", "streamable-http"),
        mcp_host=_env("MCP_HOST", "0.0.0.0"),
        mcp_port=int(_env("MCP_PORT", "8765")),
    )
