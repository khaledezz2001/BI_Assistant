"""Shared fixtures: a fake executor so tool logic is testable without SQL Server."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

import pytest

from bi_mcp.business_tools import BusinessConfig, ClientSource, Section
from bi_mcp.catalog import Catalog, Column, View
from bi_mcp.config import Settings
from bi_mcp.db import DatabaseError, QueryResult


@dataclass
class FakeExecutor:
    """Routes SQL to canned results by regex. Records every call."""

    routes: list[tuple[str, Callable[[str, Sequence[Any]], QueryResult]]] = field(default_factory=list)
    calls: list[tuple[str, tuple]] = field(default_factory=list)

    def on(self, pattern: str, columns: list[str], rows: list[list[Any]]):
        self.routes.append((pattern, lambda sql, params: QueryResult(columns, rows, len(rows), False)))
        return self

    def on_error(self, pattern: str, message: str):
        def raise_(sql, params):
            raise DatabaseError(message)

        self.routes.append((pattern, raise_))
        return self

    def execute(self, sql: str, params: Sequence[Any] = (), max_rows: int = 200) -> QueryResult:
        self.calls.append((sql, tuple(params)))
        for pattern, handler in self.routes:
            if re.search(pattern, sql, re.IGNORECASE | re.DOTALL):
                r = handler(sql, params)
                rows = r.rows[:max_rows]
                return QueryResult(r.columns, rows, r.total_rows, r.total_rows > len(rows))
        raise DatabaseError(f"FakeExecutor: no route for SQL: {sql}")


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        audit_log_path=tmp_path / "audit.jsonl",
        catalog_path=tmp_path / "views.yaml",
        business_tools_path=tmp_path / "business_tools.yaml",
        max_rows=200,
    )


@pytest.fixture
def catalog() -> Catalog:
    cat = Catalog(schema="rpt")
    cat.views["statementaccount"] = View(
        name="StatementAccount",
        description="Customer statement of account",
        columns=[
            Column("CustomerNo", "nvarchar(20)", False, "Customer id"),
            Column("CustomerName", "nvarchar(100)", True),
            Column("DocumentNo", "nvarchar(20)", False),
            Column("DueDate", "date", True),
            Column("RemainingAmount", "decimal(18,2)", True),
        ],
        business_rules=["Overdue = DueDate < today and RemainingAmount > 0"],
    )
    cat.views["task"] = View(
        name="Task",
        description="Tasks",
        columns=[
            Column("TaskId", "int", False),
            Column("CustomerNo", "nvarchar(20)", True),
            Column("Subject", "nvarchar(200)", True),
            Column("Status", "nvarchar(20)", True),
        ],
    )
    return cat


@pytest.fixture
def business() -> BusinessConfig:
    return BusinessConfig(
        client_sources=[ClientSource("StatementAccount", "CustomerNo", "CustomerName")],
        sections=[
            Section(
                key="debt",
                title="Outstanding debt",
                view="StatementAccount",
                client_column="CustomerNo",
                columns=["DocumentNo", "DueDate", "RemainingAmount"],
                where="RemainingAmount <> 0",
                order_by="DueDate ASC",
                kpis={"total_outstanding": "SUM(RemainingAmount)"},
            ),
            Section(key="quotations", title="Open quotations", status="not_available", note="No view yet"),
            Section(
                key="tasks",
                title="Active tasks",
                view="Task",
                client_column="CustomerNo",
                columns=["TaskId", "Subject", "Status"],
                where="Status <> 'Closed'",
            ),
        ],
    )


CLIENT_ROWS = [["C001", "ACME Trading LLC"], ["C002", "Nile Logistics"], ["C003", "Delta Foods Co"]]


@pytest.fixture
def executor() -> FakeExecutor:
    ex = FakeExecutor()
    ex.on(r"SELECT DISTINCT \[CustomerNo\] AS client_id", ["client_id", "client_name"], CLIENT_ROWS)
    ex.on(r"COUNT\(\*\) AS \[row_count\].*\[StatementAccount\]", ["row_count", "total_outstanding"], [[2, 1500.5]])
    ex.on(r"SELECT TOP \(20\) \[DocumentNo\]", ["DocumentNo", "DueDate", "RemainingAmount"],
          [["INV-1", "2026-10-01", 1000.5], ["INV-2", "2026-12-30", 500]])
    ex.on(r"COUNT\(\*\) AS \[row_count\].*\[Task\]", ["row_count"], [[0]])
    ex.on(r"SELECT TOP \(20\) \[TaskId\]", ["TaskId", "Subject", "Status"], [])
    return ex
