"""Config-driven business tools: client search and client briefing.

The LLM never writes SQL for these. Queries are assembled by code from
`catalog/business_tools.yaml` (written by an admin), the client id is always a
bound parameter, and every generated query still passes through the SQL guard.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from rapidfuzz import fuzz, process, utils

from .catalog import Catalog
from .db import Executor
from .sql_guard import validate_sql

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_ ]{0,127}$")


class BusinessConfigError(ValueError):
    pass


def q(ident: str) -> str:
    """Validate and bracket-quote an identifier."""
    if not _IDENT.match(ident or ""):
        raise BusinessConfigError(f"Invalid identifier in business_tools.yaml: {ident!r}")
    return f"[{ident}]"


# ---------------------------------------------------------------- config model


@dataclass
class ClientSource:
    view: str
    id_column: str
    name_column: str


@dataclass
class Section:
    key: str
    title: str
    status: str = "enabled"          # enabled | not_available
    note: str = ""
    view: str = ""
    client_column: str = ""
    columns: list[str] = field(default_factory=list)
    where: str = ""                   # trusted admin-written filter fragment
    order_by: str = ""                # trusted admin-written ORDER BY fragment
    max_rows: int = 20
    kpis: dict[str, str] = field(default_factory=dict)  # name -> aggregate expression


@dataclass
class BusinessConfig:
    client_sources: list[ClientSource] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)
    cache_ttl_seconds: int = 600

    @property
    def configured(self) -> bool:
        return bool(self.client_sources)

    @classmethod
    def load(cls, path: Path) -> "BusinessConfig":
        if not path.exists():
            return cls()
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        client = data.get("client") or {}
        sources = [
            ClientSource(view=s["view"], id_column=s["id_column"], name_column=s["name_column"])
            for s in client.get("sources", []) or []
        ]
        sections = []
        for s in (data.get("briefing") or {}).get("sections", []) or []:
            sections.append(
                Section(
                    key=s["key"],
                    title=s.get("title", s["key"]),
                    status=s.get("status", "enabled"),
                    note=s.get("note", "") or "",
                    view=s.get("view", "") or "",
                    client_column=s.get("client_column", "") or "",
                    columns=list(s.get("columns", []) or []),
                    where=s.get("where", "") or "",
                    order_by=s.get("order_by", "") or "",
                    max_rows=int(s.get("max_rows", 20)),
                    kpis=dict(s.get("kpis", {}) or {}),
                )
            )
        return cls(
            client_sources=sources,
            sections=sections,
            cache_ttl_seconds=int(client.get("cache_ttl_seconds", 600)),
        )

    def validate(self, catalog: Catalog) -> list[str]:
        """Return a list of problems (empty == OK). Checks views/columns exist in the catalog."""
        problems: list[str] = []

        def check(view: str, cols: list[str], where: str):
            v = catalog.get(view)
            if catalog.views and v is None:
                problems.append(f"{where}: view '{view}' not in catalog")
                return
            if v:
                for c in cols:
                    if c and c.lower() not in v.column_names():
                        problems.append(f"{where}: column '{c}' not in {view}")

        for s in self.client_sources:
            check(s.view, [s.id_column, s.name_column], "client.sources")
        for sec in self.sections:
            if sec.status != "enabled":
                continue
            if not sec.view or not sec.client_column:
                problems.append(f"section '{sec.key}': view and client_column are required")
                continue
            check(sec.view, [sec.client_column, *sec.columns], f"section '{sec.key}'")
        return problems


# ---------------------------------------------------------------- tools


class BusinessTools:
    def __init__(self, config: BusinessConfig, executor: Executor, schema: str = "rpt"):
        self.config = config
        self.executor = executor
        self.schema = schema
        self._clients: list[tuple[str, str]] = []  # (id, name)
        self._clients_loaded_at = 0.0

    # ----- helpers

    def _fq(self, view: str) -> str:
        return f"{q(self.schema)}.{q(view)}"

    def _run(self, sql: str, params: tuple = (), max_rows: int = 200):
        guarded = validate_sql(sql, self.schema)  # defense in depth, even for our own SQL
        return self.executor.execute(guarded.sql, params, max_rows=max_rows)

    def _load_clients(self) -> list[tuple[str, str]]:
        now = time.monotonic()
        if self._clients and now - self._clients_loaded_at < self.config.cache_ttl_seconds:
            return self._clients
        seen: dict[str, str] = {}
        for src in self.config.client_sources:
            sql = (
                f"SELECT DISTINCT {q(src.id_column)} AS client_id, {q(src.name_column)} AS client_name "
                f"FROM {self._fq(src.view)} WHERE {q(src.id_column)} IS NOT NULL"
            )
            res = self._run(sql, max_rows=200_000)
            for cid, name in res.rows:
                key = str(cid).strip()
                if key and key not in seen:
                    seen[key] = str(name or "").strip()
        self._clients = list(seen.items())
        self._clients_loaded_at = now
        return self._clients

    # ----- public

    def search_client(self, name: str, limit: int = 5) -> dict[str, Any]:
        if not self.config.configured:
            return {"status": "not_configured", "message": "Client search is not configured yet (business_tools.yaml)."}
        clients = self._load_clients()
        term = name.strip()
        exact = [c for c in clients if c[0].lower() == term.lower()]
        names = {i: c[1] for i, c in enumerate(clients)}
        matches = process.extract(
            term, names, scorer=fuzz.WRatio, processor=utils.default_process, limit=limit, score_cutoff=60
        )
        out = [{"client_id": c[0], "client_name": c[1], "score": 100} for c in exact]
        for _, score, idx in matches:
            cid, cname = clients[idx]
            if not any(o["client_id"] == cid for o in out):
                out.append({"client_id": cid, "client_name": cname, "score": round(score)})
        out = out[:limit]
        return {
            "query": term,
            "candidates": out,
            "hint": (
                "No match found. Ask the user to clarify the client name."
                if not out
                else "If several candidates are plausible, ask the user which one before building a briefing."
            ),
        }

    def build_section_sql(self, sec: Section) -> tuple[str, str]:
        """Return (detail_sql, kpi_sql) for a section. Both take one bound param: client id."""
        where = f"{q(sec.client_column)} = ?"
        if sec.where:
            where += f" AND ({sec.where})"
        cols = ", ".join(q(c) for c in sec.columns) if sec.columns else "*"
        order = f" ORDER BY {sec.order_by}" if sec.order_by else ""
        detail = f"SELECT TOP ({int(sec.max_rows)}) {cols} FROM {self._fq(sec.view)} WHERE {where}{order}"
        kpi_parts = ["COUNT(*) AS [row_count]"] + [f"{expr} AS {q(name)}" for name, expr in sec.kpis.items()]
        kpi = f"SELECT {', '.join(kpi_parts)} FROM {self._fq(sec.view)} WHERE {where}"
        return detail, kpi

    def get_client_briefing(self, client_id: str) -> dict[str, Any]:
        if not self.config.configured or not self.config.sections:
            return {"status": "not_configured", "message": "Briefing is not configured yet (business_tools.yaml)."}

        clients = dict(self._load_clients())
        cid = str(client_id).strip()
        if cid not in clients:
            return {
                "status": "client_not_found",
                "message": f"No client with id '{cid}'. Use search_client first.",
            }

        sections: list[dict[str, Any]] = []
        for sec in self.config.sections:
            entry: dict[str, Any] = {"key": sec.key, "title": sec.title}
            if sec.status != "enabled":
                entry.update(status="not_available", note=sec.note or "No data source for this section yet.")
                sections.append(entry)
                continue
            try:
                detail_sql, kpi_sql = self.build_section_sql(sec)
                kpi = self._run(kpi_sql, (cid,), max_rows=1)
                detail = self._run(detail_sql, (cid,), max_rows=sec.max_rows)
                kpis = kpi.records()[0] if kpi.rows else {}
                total = int(kpis.get("row_count") or 0)
                entry.update(
                    status="ok" if total else "empty",
                    kpis=kpis,
                    rows=detail.records(),
                    rows_shown=len(detail.rows),
                    rows_total=total,
                )
            except Exception as e:  # one broken section must not kill the briefing
                entry.update(status="error", error=str(e))
            sections.append(entry)

        return {
            "status": "ok",
            "client": {"client_id": cid, "client_name": clients[cid]},
            "sections": sections,
            "instructions": (
                "Write the briefing ONLY from these numbers. Do not invent figures. "
                "Mention sections with status 'not_available' or 'error' explicitly."
            ),
        }
