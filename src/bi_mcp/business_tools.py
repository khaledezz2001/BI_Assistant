"""Config-driven business tools: client search and client briefing.

The LLM never writes SQL for these. Queries are assembled by code from
`catalog/business_tools.yaml` (written by an admin), the client id is always a
bound parameter, and every generated query still passes through the SQL guard.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from rapidfuzz import fuzz, process, utils

from .catalog import Catalog
from .client_insights import (
    FlagConfig,
    RevenueConfig,
    analyse_revenue,
    compute_flags,
    enrich_debt_rows,
    fill_share_percentages,
    flags_section,
)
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


def _format_amounts(row: dict[str, Any]) -> dict[str, Any]:
    """Columns ending in AED become '1,234.50', so the model copies them as they are."""
    return {k: f"{float(v):,.2f}".removesuffix(".00") if k.upper().endswith("AED") and v is not None else v
            for k, v in row.items()}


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
    alt_client_column: str = ""       # optional second client id column (matched with OR)
    columns: list[str] = field(default_factory=list)
    where: str = ""                   # trusted admin-written filter fragment
    order_by: str = ""                # trusted admin-written ORDER BY fragment
    max_rows: int = 20
    kpis: dict[str, str] = field(default_factory=dict)  # name -> aggregate expression


@dataclass
class Report:
    """A company-wide list. `sql` and `totals_sql` are trusted; each `?` is bound to min_days."""

    key: str
    title: str
    sql: str
    description: str = ""
    totals_sql: str = ""
    default_min_days: int = 0
    default_limit: int = 50


@dataclass
class BusinessConfig:
    client_sources: list[ClientSource] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)
    cache_ttl_seconds: int = 600
    reports: list[Report] = field(default_factory=list)
    revenue: RevenueConfig = field(default_factory=RevenueConfig)
    flags: FlagConfig = field(default_factory=FlagConfig)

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
                    alt_client_column=s.get("alt_client_column", "") or "",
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
            reports=[Report(**{k: v for k, v in r.items() if k in Report.__dataclass_fields__})
                     for r in data.get("reports") or []],
            revenue=RevenueConfig.from_dict(data.get("revenue")),
            flags=FlagConfig.from_dict(data.get("flags")),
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
            check(sec.view, [sec.client_column, sec.alt_client_column, *sec.columns], f"section '{sec.key}'")
        for rep in self.reports:
            for sql in filter(None, (rep.sql, rep.totals_sql)):
                try:
                    for name in validate_sql(sql, catalog.schema).tables:
                        check(name.split(".")[-1], [], f"report '{rep.key}'")
                except Exception as e:
                    problems.append(f"report '{rep.key}': {e}")
        if self.revenue.enabled:
            check(self.revenue.view, self.revenue.columns(), "revenue")
            if "?" not in self.revenue.client_filter:
                problems.append("revenue: client_filter must contain at least one ? for the client id")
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
        best = self._best_match(term, clients)
        if best:
            chosen = next((o for o in out if o["client_id"] == best[0]),
                          {"client_id": best[0], "client_name": best[1], "score": 100})
            out = [chosen] + [o for o in out if o["client_id"] != best[0]]
        out = out[:limit]
        if best:
            hint = "best_match is clearly the right client. Use it. Do not ask the user to confirm."
        elif out:
            hint = "No clear match: several names are close. Ask the user which one before continuing."
        else:
            hint = "No match found. Ask the user to clarify the client name."
        return {
            "query": term,
            "best_match": {"client_id": best[0], "client_name": best[1]} if best else None,
            "candidates": out,
            "hint": hint,
        }

    @staticmethod
    def _best_match(term: str, clients: list[tuple[str, str]]) -> tuple[str, str] | None:
        """The one client that is clearly meant, or None when the name is short, weak or ambiguous.

        Clear = exact id, exact name, or a strong match that is well ahead of every other client.
        """
        same_id = [c for c in clients if c[0].lower() == term.lower()]
        if len(same_id) == 1:
            return same_id[0]
        norm = utils.default_process(term)
        same_name = [c for c in clients if utils.default_process(c[1]) == norm]
        if len(same_name) == 1:
            return same_name[0]
        if len(norm) < 3 or not clients:
            return None
        scored = sorted(
            ((fuzz.partial_ratio(norm, utils.default_process(c[1])) if len(c[1]) >= len(norm)
              else fuzz.ratio(norm, utils.default_process(c[1])), c) for c in clients),
            key=lambda x: -x[0],
        )
        runner_up = scored[1][0] if len(scored) > 1 else 0
        return scored[0][1] if scored[0][0] >= 90 and scored[0][0] - runner_up >= 12 else None

    def build_section_sql(self, sec: Section) -> tuple[str, str]:
        """Return (detail_sql, kpi_sql) for a section. The client id is bound once per client column."""
        where = f"{q(sec.client_column)} = ?"
        if sec.alt_client_column:
            where = f"({where} OR {q(sec.alt_client_column)} = ?)"
        if sec.where:
            where += f" AND ({sec.where})"
        cols = ", ".join(q(c) for c in sec.columns) if sec.columns else "*"
        order = f" ORDER BY {sec.order_by}" if sec.order_by else ""
        detail = f"SELECT TOP ({int(sec.max_rows)}) {cols} FROM {self._fq(sec.view)} WHERE {where}{order}"
        kpi_parts = ["COUNT(*) AS [row_count]"] + [f"{expr} AS {q(name)}" for name, expr in sec.kpis.items()]
        kpi = f"SELECT {', '.join(kpi_parts)} FROM {self._fq(sec.view)} WHERE {where}"
        return detail, kpi

    def build_revenue_sql(self) -> tuple[str, int]:
        """Return (sql, number_of_client_id_params) for line-level billing."""
        rc = self.config.revenue
        cols = ", ".join(q(c) for c in rc.columns())
        sql = (
            f"SELECT TOP ({int(rc.max_rows)}) {cols} FROM {self._fq(rc.view)} "
            f"WHERE ({rc.client_filter}) ORDER BY {q(rc.date_column)}"
        )
        return sql, rc.client_filter.count("?")

    def _as_at(self) -> dt.date:
        """Data date from rpt.RefreshStatus; falls back to today."""
        try:
            res = self._run(
                "SELECT TOP 1 AsAtDate FROM rpt.RefreshStatus ORDER BY LastRefreshed DESC", max_rows=1
            )
            if res.rows and res.rows[0][0]:
                v = res.rows[0][0]
                if isinstance(v, dt.datetime):
                    return v.date()
                if isinstance(v, dt.date):
                    return v
                return dt.date.fromisoformat(str(v)[:10])
        except Exception:
            pass
        return dt.date.today()

    def _add_insights(self, cid: str, sections: list[dict[str, Any]], as_at: dt.date) -> None:
        """Add the 'revenue' (billing by service) and 'flags' (points to raise) sections in place."""
        by_key = {s["key"]: s for s in sections}
        analysis = None
        fill_share_percentages(by_key.get("ownership"), by_key.get("structure"))
        if self.config.revenue.enabled:
            try:
                sql, n = self.build_revenue_sql()
                res = self._run(sql, (cid,) * n, max_rows=self.config.revenue.max_rows)
                analysis = analyse_revenue(res.records(), self.config.revenue)
                rev = analysis["section"]
                if res.truncated:
                    rev["note"] = f"Only the first {self.config.revenue.max_rows} billing lines were read."
                enrich_debt_rows(by_key.get("debt"), analysis["invoice_services"])
            except Exception as e:  # billing detail must not kill the briefing
                rev = {"key": "revenue", "title": "What we billed, by service", "status": "error", "error": str(e)}
            pos = next((i + 1 for i, s in enumerate(sections) if s["key"] == "sales"), 0)
            sections.insert(pos, rev)
            by_key["revenue"] = rev
        if self.config.flags.enabled:
            try:
                flags = compute_flags(by_key, analysis, as_at, self.config.flags)
                sections.append(flags_section(flags))
            except Exception as e:
                sections.append({"key": "flags", "title": "Points to raise", "status": "error", "error": str(e)})

    def get_report(self, report: str, min_days: int | None = None, limit: int | None = None) -> dict[str, Any]:
        rep = next((r for r in self.config.reports if r.key == report), None)
        if rep is None:
            return {"status": "unknown_report",
                    "available": [{"report": r.key, "description": r.description} for r in self.config.reports]}
        days = rep.default_min_days if min_days is None else int(min_days)
        res = self._run(rep.sql, (days,) * rep.sql.count("?"), max_rows=limit or rep.default_limit)
        totals: dict[str, Any] = {}
        if rep.totals_sql:
            t = self._run(rep.totals_sql, (days,) * rep.totals_sql.count("?"), max_rows=1)
            totals = t.records()[0] if t.rows else {}
        return {
            "status": "ok",
            "as_at": self._as_at().isoformat(),
            "title": rep.title,
            "filter": f"more than {days} days",
            "totals": _format_amounts(totals),
            "rows": [_format_amounts(r) for r in res.records()],
            "rows_shown": len(res.rows),
            "rows_total": res.total_rows,
            "instructions": "Use totals for counts and sums. Do not add up rows. "
                            "If rows_total is larger than rows_shown, say how many are shown.",
        }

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
                params = (cid, cid) if sec.alt_client_column else (cid,)
                kpi = self._run(kpi_sql, params, max_rows=1)
                detail = self._run(detail_sql, params, max_rows=sec.max_rows)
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

        as_at = self._as_at()
        self._add_insights(cid, sections, as_at)

        return {
            "status": "ok",
            "as_at": as_at.isoformat(),
            "client": {"client_id": cid, "client_name": clients[cid],
                       "display_name": f"{clients[cid]} (client {cid})"},
            "sections": sections,
            "instructions": (
                "Write the briefing ONLY from these numbers. Do not invent figures. "
                "For 'what did we sell' use the 'revenue' section (by service, fees vs disbursements). "
                "For shareholders and officers use 'ownership' and 'officers'. "
                "For points to raise use the 'flags' section. "
                "Mention sections with status 'not_available' or 'error' explicitly."
            ),
        }
