"""Refresh catalog/views.yaml from the live database and describe what is new.

    uv run python scripts/refresh_catalog.py

Only runs SELECT statements. Writes:
  catalog/views.yaml           refreshed (existing descriptions are kept)
  db/metadata/rpt_metadata.csv view structure
  logs/new_views_report.md     columns, row counts, type/status values. No client rows.
  logs/client_samples.md       REAL client rows for the test clients. Keep it private.
"""

from __future__ import annotations

import csv
import re
import sys
from dataclasses import replace
from pathlib import Path

from bi_mcp.catalog import Catalog, import_metadata_csv
from bi_mcp.config import load_settings
from bi_mcp.db import MssqlExecutor

ROOT = Path(__file__).resolve().parents[1]
NEW_VIEWS = [
    "AltusNomineePosition", "Client", "ClientPosition", "ClientStructureExceptions",
    "ClientStructureSummary", "JobController", "RevenueRecon", "RevenueReconSummary",
    "Staff", "UAELicence", "UAEPersonRenewal",
]
CODES = "('1621','1703','1314')"
KIND_COLUMN = re.compile(r"(type|status|role|kind|category|severity|scope|basis)$|^(position|exception|issue)$", re.I)

METADATA_SQL = """
SELECT s.name AS schema_name, v.name AS view_name, c.column_id AS ordinal,
       c.name AS column_name, t.name AS data_type, c.max_length, c.precision, c.scale,
       c.is_nullable
FROM sys.views v
JOIN sys.schemas s ON s.schema_id = v.schema_id
JOIN sys.columns c ON c.object_id = v.object_id
JOIN sys.types t ON t.user_type_id = c.user_type_id
WHERE s.name = ?
ORDER BY v.name, c.column_id
"""


def sql_type(r: dict) -> str:
    t, n = r["data_type"], r["max_length"]
    if t in ("varchar", "char", "varbinary", "binary"):
        return f"{t}({'max' if n == -1 else n})"
    if t in ("nvarchar", "nchar"):
        return f"{t}({'max' if n == -1 else n // 2})"
    if t in ("decimal", "numeric"):
        return f"{t}({r['precision']},{r['scale']})"
    return t


def table(res) -> str:
    def cell(v):
        return "" if v is None else str(v).replace("|", "/").replace("\n", " ").replace("\r", " ")
    if not res.rows:
        return "_no rows_"
    lines = ["| " + " | ".join(res.columns) + " |", "|" + "---|" * len(res.columns)]
    lines += ["| " + " | ".join(cell(v) for v in row) + " |" for row in res.rows]
    if res.truncated:
        lines.append(f"\n_first {len(res.rows)} rows only_")
    return "\n".join(lines)


def main(executor=None, settings=None, root: Path = ROOT) -> int:
    s = settings or load_settings()
    ex = executor or MssqlExecutor(replace(s, query_timeout=max(s.query_timeout, 120)))
    problems: list[str] = []

    def run(sql, params=(), max_rows=200):
        try:
            return ex.execute(sql, params, max_rows=max_rows)
        except Exception as e:  # report it and carry on
            problems.append(f"{e}  <- {' '.join(sql.split())[:130]}")
            return None

    # ---- 1. refresh the catalog
    meta = run(METADATA_SQL, (s.allowed_schema,), max_rows=100_000)
    if meta is None or not meta.rows:
        print("Could not read the view structure. Nothing was changed.", *problems, sep="\n")
        return 1
    records = meta.records()
    csv_path = root / "db" / "metadata" / "rpt_metadata.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["schema_name", "view_name", "ordinal", "column_name", "data_type", "is_nullable"])
        for r in records:
            w.writerow([r["schema_name"], r["view_name"], r["ordinal"], r["column_name"],
                        sql_type(r), "YES" if r["is_nullable"] else "NO"])
    before = Catalog.load(s.catalog_path)
    after = import_metadata_csv(csv_path, before, schema=s.allowed_schema)
    lost = sorted(before.views[k].name for k in before.views if k not in after.views)
    if lost:
        print(f"STOPPED: this login no longer sees {', '.join(lost)}. catalog/views.yaml was NOT changed.")
        return 1
    after.save(s.catalog_path)
    cols = {v.name: {c.name for c in v.columns} for v in after.views.values()}

    # ---- 2. report without client rows
    out = ["# New views report", "", f"Views in catalog: {len(before.views)} before, {len(after.views)} now", ""]
    r = run("SELECT * FROM rpt.RefreshStatus")
    out += ["## Data date", "", table(r) if r else "_failed_", "", "## Changed columns in existing views", ""]
    changed = False
    for k, v in sorted(after.views.items()):
        if k not in before.views:
            continue
        old, new = {c.name for c in before.views[k].columns}, {c.name for c in v.columns}
        if old != new:
            changed = True
            out.append(f"- {v.name}: added {sorted(new - old) or 'none'}, removed {sorted(old - new) or 'none'}")
    if not changed:
        out.append("none")

    shown = sorted(set(NEW_VIEWS) | {v.name for k, v in after.views.items() if k not in before.views})
    for name in shown:
        out += ["", f"## {name}", ""]
        if name not in cols:
            out.append("**Not visible to this login.**")
            problems.append(f"rpt.{name} is not visible to this login")
            continue
        n = run(f"SELECT COUNT(*) AS n FROM rpt.[{name}]")
        out += [f"Rows: {n.rows[0][0] if n else 'failed'}", ""]
        out += [f"- {c.name}: {c.type}" for c in after.views[name.lower()].columns]
        for c in sorted(x for x in cols[name] if KIND_COLUMN.search(x)):
            d = run(f"SELECT TOP 31 [{c}] AS value, COUNT(*) AS n FROM rpt.[{name}] GROUP BY [{c}] ORDER BY COUNT(*) DESC")
            if d and 0 < len(d.rows) <= 30:
                out += ["", f"Values of {c}: " + "; ".join(f"{a} ({b})" for a, b in d.rows)]

    out += ["", "## Client codes used by more than one company", ""]
    if {"ClientCode", "CompanyCode"} <= cols.get("Client", set()):
        r = run("SELECT COUNT(*) AS shared_codes FROM (SELECT ClientCode FROM rpt.Client "
                "GROUP BY ClientCode HAVING COUNT(DISTINCT CompanyCode) > 1) x")
        out.append(table(r) if r else "_failed_")
    else:
        out.append("rpt.Client has no ClientCode + CompanyCode")

    # ---- 3. real rows for the test clients, in a separate private file
    samples = ["# Client samples (REAL client data: do not commit or share widely)"]

    def sample(title, sql, params=(), max_rows=100):
        res = run(sql, params, max_rows)
        samples.extend(["", f"## {title}", "", table(res) if res else "_failed_"])

    for name in shown:
        c = cols.get(name, set())
        if "ClientCode" in c:
            sample(name, f"SELECT * FROM rpt.[{name}] WHERE ClientCode IN {CODES}")
        elif {"LinkClientCode", "EmployerClientCode"} <= c:
            sample(name, f"SELECT * FROM rpt.[{name}] WHERE LinkClientCode IN {CODES} OR EmployerClientCode IN {CODES}")
    want = [c for c in ("CompanyCode", "InvoiceNo", "InvoiceDate", "DocKind", "ServiceDescription",
                        "LineDescription", "RevenueCategory", "NetAmountLocal") if c in cols["RevenueLine"]]
    where = f"ClientCode IN {CODES}" if "ClientCode" in cols["RevenueLine"] else (
        "InvoiceNo COLLATE DATABASE_DEFAULT IN (SELECT NavDocumentNo COLLATE DATABASE_DEFAULT "
        f"FROM rpt.NavSalesInvoice WHERE CustomerNo IN {CODES} UNION SELECT R2InvoiceNo COLLATE DATABASE_DEFAULT "
        f"FROM rpt.NavSalesInvoice WHERE CustomerNo IN {CODES})")
    sample("RevenueLine", f"SELECT {', '.join(want)} FROM rpt.RevenueLine WHERE {where} ORDER BY InvoiceDate", (), 300)

    out += ["", "## Problems", ""] + ([f"- {p}" for p in problems] or ["none"])
    logs = root / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "new_views_report.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    (logs / "client_samples.md").write_text("\n".join(samples) + "\n", encoding="utf-8")

    print(f"Views: {len(before.views)} -> {len(after.views)}   Problems: {len(problems)}")
    for p in problems:
        print("  -", p)
    print("Wrote logs/new_views_report.md (no client rows) and logs/client_samples.md (real client data)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
