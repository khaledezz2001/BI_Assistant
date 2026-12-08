"""Command line: `bi-mcp serve | check | import-metadata <csv>`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .catalog import Catalog, import_metadata_csv
from .config import load_settings


def cmd_import(args) -> int:
    s = load_settings()
    existing = Catalog.load(s.catalog_path)
    cat = import_metadata_csv(Path(args.csv), existing, schema=s.allowed_schema)
    cat.save(s.catalog_path)
    print(f"Imported {len(cat.views)} views into {s.catalog_path}:")
    for v in sorted(cat.views.values(), key=lambda v: v.name.lower()):
        print(f"  {s.allowed_schema}.{v.name:<28} {len(v.columns):>3} columns")
    return 0


def cmd_check(args) -> int:
    """Connectivity + permission self-test. Run it with the mis_ai_reader credentials."""
    from .business_tools import BusinessConfig
    from .db import DatabaseError, MssqlExecutor

    s = load_settings()
    ex = MssqlExecutor(s)
    ok = True

    def report(label: str, passed: bool, detail: str = ""):
        nonlocal ok
        ok &= passed
        print(f"  [{'PASS' if passed else 'FAIL'}] {label}{(' - ' + detail) if detail else ''}")

    print(f"Server {s.mssql_host},{s.mssql_port}  db={s.mssql_database}  user={s.mssql_user}")

    print("\n1. Connectivity")
    try:
        r = ex.execute("SELECT SUSER_SNAME() AS login_name, DB_NAME() AS db, @@VERSION AS version")
        login, db, ver = r.rows[0]
        report("connect", True, f"login={login} db={db}")
        print(f"         {str(ver).splitlines()[0]}")
    except DatabaseError as e:
        report("connect", False, str(e))
        return 1

    print("\n2. Catalog views are readable")
    cat = Catalog.load(s.catalog_path)
    if not cat.views:
        report("catalog loaded", False, f"{s.catalog_path} is empty - run import-metadata first")
    for v in sorted(cat.views.values(), key=lambda v: v.name.lower()):
        try:
            r = ex.execute(f"SELECT COUNT_BIG(*) FROM [{s.allowed_schema}].[{v.name}]", max_rows=1)
            report(f"{s.allowed_schema}.{v.name}", True, f"{r.rows[0][0]} rows")
        except DatabaseError as e:
            report(f"{s.allowed_schema}.{v.name}", False, str(e))

    print("\n3. Database denies everything outside the allowed schema (bypasses the app guard on purpose)")
    try:
        r = ex.execute(
            "SELECT s.name, o.name FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id "
            "WHERE o.type IN ('U','V') AND s.name <> ?", (s.allowed_schema,), max_rows=1000
        )
        visible = [f"{a}.{b}" for a, b in r.rows]
        report("no objects visible outside schema", not visible,
               f"{len(visible)} visible: {', '.join(visible[:8])}" if visible else "none visible")
        for name in visible[:5]:
            sch, obj = name.split(".", 1)
            try:
                ex.execute(f"SELECT TOP 1 * FROM [{sch}].[{obj}]", max_rows=1)
                report(f"SELECT on {name} denied", False, "query succeeded!")
            except DatabaseError:
                report(f"SELECT on {name} denied", True)
    except DatabaseError as e:
        report("metadata query", False, str(e))

    for label, sql in [
        ("CREATE TABLE denied", "CREATE TABLE dbo.__bi_probe (a int)"),
        ("DELETE denied", f"DELETE FROM [{s.allowed_schema}].[{next(iter(cat.views.values())).name}] WHERE 1 = 0"
         if cat.views else None),
    ]:
        if not sql:
            continue
        try:
            ex.execute(sql, max_rows=1)
            report(label, False, "statement succeeded (it was rolled back, but the login has write rights!)")
        except DatabaseError as e:
            report(label, True, str(e)[:90])

    print("\n4. business_tools.yaml")
    biz = BusinessConfig.load(s.business_tools_path)
    if not biz.configured:
        print("  [SKIP] not configured yet")
    else:
        problems = biz.validate(cat)
        report("config valid against catalog", not problems, "; ".join(problems))

    print("\nRESULT:", "ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


def cmd_serve(args) -> int:
    from .server import serve

    serve()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bi-mcp", description="MIS SQL MCP server")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="run the MCP server (default)")
    sub.add_parser("check", help="connectivity and permission self-test")
    imp = sub.add_parser("import-metadata", help="import view metadata CSV into catalog/views.yaml")
    imp.add_argument("csv")
    args = p.parse_args(argv)
    handler = {"check": cmd_check, "import-metadata": cmd_import}.get(args.cmd, cmd_serve)
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
