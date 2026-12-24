"""Check the briefing data for one client against the live database (SELECT only, no LLM).

    python scripts/check_client.py 1621             # statuses and totals, no names
    python scripts/check_client.py 1621 --rows      # also prints the rows (REAL client data)
    python scripts/check_client.py --search "Veridis Advisers"
"""

import argparse
import json
import sys

from bi_mcp.business_tools import BusinessConfig, BusinessTools
from bi_mcp.config import load_settings
from bi_mcp.db import MssqlExecutor


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("client", nargs="?")
    p.add_argument("--rows", action="store_true")
    p.add_argument("--search")
    a = p.parse_args()
    s = load_settings()
    ex = MssqlExecutor(s)
    tools = BusinessTools(BusinessConfig.load(s.business_tools_path), ex, s.allowed_schema)
    if a.search:
        r = tools.search_client(a.search)
        print("best match:", r["best_match"])
        print("candidates:", [(c["client_id"], c["client_name"]) for c in r["candidates"]])
    if not a.client:
        return 0
    b = tools.get_client_briefing(a.client)
    if b["status"] != "ok":
        print(b)
        return 1
    print(f"Client {a.client}, data as at {b['as_at']}, briefing size {len(json.dumps(b, default=str)):,} characters")
    bad = 0
    for sec in b["sections"]:
        bad += sec["status"] == "error"
        print(f"  {sec['key']:<17} {sec['status']:<6} rows {sec.get('rows_total', 0):>3}  {sec.get('error', '')}")
        if a.rows:
            for row in sec.get("rows") or []:
                print("      ", json.dumps(row, default=str, ensure_ascii=False))
    sec = {x["key"]: x for x in b["sections"]}
    lines = (sec["revenue"].get("kpis") or {}).get("total_net_local", 0)
    nav = (sec["sales"].get("kpis") or {}).get("net_total_aed") or 0
    foreign = (sec["sales"].get("kpis") or {}).get("foreign_currency_invoices") or 0
    print(f"Billing lines {lines:,.2f}  vs  NAV invoices {float(nav):,.2f}  difference {lines - float(nav):,.2f}"
          + (f"  ({foreign} foreign-currency invoices are not in the NAV figure)" if foreign else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
