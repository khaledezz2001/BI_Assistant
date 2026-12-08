"""Database access layer (read-only) for MS SQL Server via pyodbc."""

from __future__ import annotations

import datetime as dt
import decimal
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

from .config import Settings


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    total_rows: int
    truncated: bool
    total_is_lower_bound: bool = False
    elapsed_ms: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "columns": self.columns,
            "rows": self.rows,
            "rows_returned": len(self.rows),
            "total_rows": self.total_rows,
            "total_is_lower_bound": self.total_is_lower_bound,
            "truncated": self.truncated,
            "elapsed_ms": self.elapsed_ms,
            **self.extra,
        }

    def records(self) -> list[dict[str, Any]]:
        return [dict(zip(self.columns, r)) for r in self.rows]


class Executor(Protocol):
    """Anything that can run a (pre-validated) SELECT and return a QueryResult."""

    def execute(self, sql: str, params: Sequence[Any] = (), max_rows: int = 200) -> QueryResult: ...


def to_jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<binary {len(bytes(value))} bytes>"
    return str(value)


class DatabaseError(RuntimeError):
    """DB-side error with a message safe to show to the model."""


class MssqlExecutor:
    def __init__(self, settings: Settings):
        self.settings = settings

    def _connect(self):
        import pyodbc  # imported lazily so tests don't need the ODBC driver

        conn = pyodbc.connect(
            self.settings.connection_string(),
            timeout=10,          # login timeout
            autocommit=False,    # every call is rolled back: belt and braces
            readonly=True,
        )
        conn.timeout = self.settings.query_timeout  # per-statement timeout
        return conn

    def execute(self, sql: str, params: Sequence[Any] = (), max_rows: int = 200) -> QueryResult:
        import pyodbc

        scan_limit = max(self.settings.count_scan_limit, max_rows)
        start = time.perf_counter()
        try:
            conn = self._connect()
        except pyodbc.Error as e:
            raise DatabaseError(f"Could not connect to the MIS database: {_short(e)}") from e
        try:
            cur = conn.cursor()
            cur.execute(sql, *params) if params else cur.execute(sql)
            if cur.description is None:
                return QueryResult([], [], 0, False, elapsed_ms=_ms(start))
            columns = [d[0] or f"col{i + 1}" for i, d in enumerate(cur.description)]
            rows: list[list[Any]] = []
            total = 0
            lower_bound = False
            while True:
                batch = cur.fetchmany(1000)
                if not batch:
                    break
                for r in batch:
                    total += 1
                    if len(rows) < max_rows:
                        rows.append([to_jsonable(v) for v in r])
                if total >= scan_limit:
                    lower_bound = True
                    break
            return QueryResult(
                columns=columns,
                rows=rows,
                total_rows=total,
                truncated=total > len(rows),
                total_is_lower_bound=lower_bound,
                elapsed_ms=_ms(start),
            )
        except pyodbc.Error as e:
            raise DatabaseError(_short(e)) from e
        finally:
            try:
                conn.rollback()
            finally:
                conn.close()


def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


def _short(e: Exception) -> str:
    """Compact pyodbc error text: '[42S02] ... Invalid object name 'rpt.X'.'"""
    args = getattr(e, "args", ())
    if len(args) >= 2:
        state, msg = args[0], str(args[1])
        # strip driver prefixes like "[Microsoft][ODBC Driver 18 for SQL Server][SQL Server]"
        msg = msg.split("]")[-1].strip() if "]" in msg else msg
        msg = msg.split("(")[0].strip() if msg.endswith(")") and "(SQLExecDirectW)" in msg else msg
        return f"[{state}] {msg}"
    return str(e)
