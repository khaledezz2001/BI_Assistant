"""Tests for billing by service, debt enrichment, points to raise and the Part A fixes."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from bi_agent.evals import GoldenQuestion, score_answer, unverified_numbers
from bi_agent.orchestrator import AgentResponse, clean_answer
from bi_mcp.business_tools import BusinessConfig, BusinessTools, ClientSource, Section
from bi_mcp.client_insights import (
    FlagConfig,
    RevenueConfig,
    analyse_revenue,
    compute_flags,
    enrich_debt_rows,
)
from bi_mcp.db import QueryResult
from bi_mcp.sql_guard import validate_sql

AS_AT = dt.date(2026, 11, 23)
REV_COLS = ["InvoiceNo", "InvoiceDate", "ServiceDescription", "RevenueCategory",
            "NetAmountLocal", "VATAmount", "RateToLocal", "DocKind"]


def _rev_rows():
    rows = [
        ["AD2600349", "2026-06-04", "Representative services", "Fee", 27000, 1350, 1, "Invoice"],
        ["AD2600349", "2026-06-04", "Change of management", "Fee", 2300, 115, 1, "Invoice"],
        ["AD2600264", "2026-05-08", "Visa cancellation", "Fee", 500, 25, 1, "Invoice"],
        ["AD2600265", "2026-05-08", "Immigration fees", "Disbursement", 3000, 0, 1, "Invoice"],
        ["AD2600196CR", "2026-07-02", "Immigration fees", "Disbursement", 1000, 0, 1, "Credit Memo"],
    ]
    # monthly payslip fee Jan-Jul, then nothing
    for m in range(1, 8):
        rows.append([f"AD26P{m:02d}", f"2026-{m:02d}-28", "Payslip fee", "Fee", 300, 15, 1, "Invoice"])
    return [dict(zip(REV_COLS, r)) for r in rows]


# ---------------------------------------------------------------- revenue


def test_analyse_revenue_groups_by_service():
    a = analyse_revenue(_rev_rows(), RevenueConfig(view="RevenueLine", client_filter="x = ?"))
    sec = a["section"]
    assert sec["key"] == "revenue" and sec["status"] == "ok"
    assert sec["rows"][0]["Service"] == "Representative services"      # largest first
    k = sec["kpis"]
    assert k["fees_net_local"] == 27000 + 2300 + 500 + 7 * 300
    assert k["disbursements_net_local"] == 3000 - 1000                  # credit memo made negative
    assert k["total_net_local"] == k["fees_net_local"] + k["disbursements_net_local"]
    payslip = next(r for r in a["recurring"] if r["service"] == "Payslip fee")
    assert payslip["months_billed"] == 7 and payslip["last_billed"] == "2026-07-28"
    assert 28 <= payslip["typical_gap_days"] <= 31
    inv = a["invoice_services"]["AD2600349"]
    assert inv["services"] == ["Representative services", "Change of management"]
    assert inv["net_local"] == 29300 and inv["vat_local"] == 1465


def test_analyse_revenue_empty():
    a = analyse_revenue([], RevenueConfig())
    assert a["section"]["status"] == "empty" and a["section"]["rows"] == []


def test_enrich_debt_rows_adds_service():
    a = analyse_revenue(_rev_rows(), RevenueConfig())
    debt = {"rows": [{"DocumentNo": "AD26P07", "RemainingAmountLCY": 315},
                     {"DocumentNo": "UNKNOWN", "RemainingAmountLCY": 10}]}
    assert enrich_debt_rows(debt, a["invoice_services"]) == 1
    assert debt["rows"][0]["Service"] == "Payslip fee"
    assert debt["rows"][1]["Service"] == ""


# ---------------------------------------------------------------- flags


def _sections(**over):
    base = {
        "debt": {"status": "ok", "rows": [
            {"DocumentNo": "AD26P07", "RemainingAmountLCY": 315, "DaysOverdue": 116, "Service": "Payslip fee"},
            {"DocumentNo": "AD2600282", "RemainingAmountLCY": 8400, "DaysOverdue": 181},
            {"DocumentNo": "AD2600699", "RemainingAmountLCY": 157.5, "DaysOverdue": 14},
        ]},
        "tasks": {"status": "ok", "rows": [
            {"TaskType": "License renewal", "DaysPastDue": -146, "InReminderWindow": 0},
            {"TaskType": "Visa of Employee", "DaysPastDue": -444, "InReminderWindow": 0},
        ]},
        "wip": {"status": "empty", "rows": []},
        "quotations": {"status": "ok", "rows": [
            {"ChargeHeaderID": 99, "HeaderDescription": "Liquidation", "NetValueLocal": 13780, "DaysOpen": 671, "IsStale": 1},
        ]},
    }
    base.update(over)
    return base


def test_flags_cover_the_smx_points():
    a = analyse_revenue(_rev_rows(), RevenueConfig())
    flags = compute_flags(_sections(), a, AS_AT, FlagConfig())
    codes = [f["code"] for f in flags]
    assert "recurring_stopped" in codes                 # payslip fee stopped after July
    assert "small_old_invoice" in codes                 # AED 315, 116 days
    assert "old_invoice" in codes                       # AED 8,400, 181 days
    assert "cancellation_vs_open_task" in codes         # visa cancellation billed, visa task open
    assert "stale_quote" in codes
    assert a["section"]["summary"].endswith("Largest fee service: Representative services, AED 27,000 (85% of fees).")
    assert "tasks_without_wip" not in codes             # no task is due yet
    assert flags[0]["severity"] == "high"               # sorted by severity
    stopped = next(f for f in flags if f["code"] == "recurring_stopped")["point"]
    assert "Payslip fee" in stopped and "28 Jul 2026" in stopped
    small = next(f for f in flags if f["code"] == "small_old_invoice")["point"]
    assert "AED 315" in small and "Payslip fee" in small
    assert not any("AD2600699" in f["point"] for f in flags)   # 14 days: nothing to raise


def test_flag_tasks_due_without_wip():
    tasks = {"status": "ok", "rows": [{"TaskType": "Lease renewal", "DaysPastDue": 3, "InReminderWindow": 0}]}
    flags = compute_flags(_sections(tasks=tasks), None, AS_AT, FlagConfig())
    assert "tasks_without_wip" in [f["code"] for f in flags]
    wip = {"status": "ok", "rows": [{"NetValueLocal": 100}]}
    flags = compute_flags(_sections(tasks=tasks, wip=wip), None, AS_AT, FlagConfig())
    assert "tasks_without_wip" not in [f["code"] for f in flags]


def test_recurring_not_stopped_when_recent():
    a = analyse_revenue(_rev_rows(), RevenueConfig())
    flags = compute_flags({}, a, dt.date(2026, 8, 20), FlagConfig())  # 23 days after last payslip
    assert "recurring_stopped" not in [f["code"] for f in flags]


def test_flags_disabled_and_capped():
    a = analyse_revenue(_rev_rows(), RevenueConfig())
    assert compute_flags(_sections(), a, AS_AT, FlagConfig(enabled=False)) == []
    assert len(compute_flags(_sections(), a, AS_AT, FlagConfig(max_flags=2))) == 2


# ---------------------------------------------------------------- wired into the briefing


def _business_with_revenue() -> BusinessConfig:
    return BusinessConfig(
        client_sources=[ClientSource("StatementAccount", "CustomerNo", "CustomerName")],
        sections=[
            Section(key="sales", title="Sales", view="StatementAccount", client_column="CustomerNo",
                    columns=["DocumentNo"]),
            Section(key="debt", title="Debt", view="StatementAccount", client_column="CustomerNo",
                    columns=["DocumentNo", "DueDate", "RemainingAmount"], where="RemainingAmount <> 0",
                    order_by="DueDate ASC"),
        ],
        revenue=RevenueConfig(
            view="RevenueLine",
            client_filter="InvoiceNo IN (SELECT DocumentNo FROM rpt.StatementAccount WHERE CustomerNo = ?)",
        ),
    )


def _executor_with_revenue(executor):
    executor.on(r"FROM rpt\.RefreshStatus", ["AsAtDate"], [["2026-11-23"]])
    executor.on(r"\[RevenueLine\]", REV_COLS, [list(r.values()) for r in _rev_rows()])
    executor.on(r"COUNT\(\*\) AS \[row_count\] FROM \[rpt\]\.\[StatementAccount\] WHERE \[CustomerNo\] = \?$",
                ["row_count"], [[1]])
    executor.on(r"SELECT TOP \(20\) \[DocumentNo\] FROM", ["DocumentNo"], [["AD26P07"]])
    debt = QueryResult(["DocumentNo", "DueDate", "RemainingAmount", "DaysOverdue"],
                       [["AD26P07", "2026-07-30", 315, 116]], 1, False)
    executor.routes.insert(0, (r"SELECT TOP \(20\) \[DocumentNo\], \[DueDate\]", lambda s, p: debt))
    return executor


def test_briefing_includes_revenue_flags_and_services(executor):
    tools = BusinessTools(_business_with_revenue(), _executor_with_revenue(executor))
    r = tools.get_client_briefing("C001")
    keys = [s["key"] for s in r["sections"]]
    assert keys == ["sales", "revenue", "debt", "flags"]      # revenue right after sales
    assert r["as_at"] == "2026-11-23"
    s = {x["key"]: x for x in r["sections"]}
    assert s["revenue"]["rows"][0]["Service"] == "Representative services"
    assert s["debt"]["rows"][0]["Service"] == "Payslip fee"
    points = " ".join(row["Point"] for row in s["flags"]["rows"])
    assert "Payslip fee" in points and "AED 315" in points
    rev_call = next(c for c in executor.calls if "[RevenueLine]" in c[0])
    assert rev_call[1] == ("C001",)                             # client id bound once per ?


def test_revenue_error_does_not_kill_briefing(executor):
    ex = _executor_with_revenue(executor)
    ex.routes.insert(0, (r"\[RevenueLine\]", lambda s, p: (_ for _ in ()).throw(RuntimeError("bad join"))))
    r = BusinessTools(_business_with_revenue(), ex).get_client_briefing("C001")
    s = {x["key"]: x for x in r["sections"]}
    assert s["revenue"]["status"] == "error" and "bad join" in s["revenue"]["error"]
    assert s["debt"]["status"] == "ok" and "flags" in s


def test_revenue_sql_passes_guard_and_counts_params(executor):
    tools = BusinessTools(_business_with_revenue(), executor)
    sql, n = tools.build_revenue_sql()
    assert n == 1
    assert set(validate_sql(sql).tables) == {"rpt.RevenueLine", "rpt.StatementAccount"}


def test_revenue_config_validation(catalog):
    cfg = _business_with_revenue()
    cfg.revenue.client_filter = "InvoiceNo IS NOT NULL"
    assert any("client_filter" in p for p in cfg.validate(catalog))


def test_example_yaml_enables_revenue_and_flags():
    cfg = BusinessConfig.load(Path(__file__).parents[1] / "catalog" / "business_tools.example.yaml")
    assert cfg.revenue.enabled and cfg.revenue.client_filter.count("?") == 1
    assert cfg.revenue.line_column == "LineDescription"
    assert cfg.flags.enabled and cfg.flags.old_invoice_days == 180


# ---------------------------------------------------------------- Part A fixes


def test_clean_answer_drops_narration_paragraph():
    q6 = ("I now have the top clients by overdue debt. Let me provide a clear answer with the top clients.\n\n"
          "The clients with the highest overdue debt are:\n\n| Client | Total |")
    assert clean_answer(q6).startswith("The clients with the highest overdue debt are:")
    q7 = ("I found 27 open quotations that are older than 180 days. Let me present this information "
          "in a clear format.\n\nThere are **27 open quotations older than 180 days** as at 23 Nov 2026.")
    assert clean_answer(q7).startswith("There are **27 open quotations")


def test_clean_answer_strips_leading_narration_sentence_and_keeps_normal_text():
    assert clean_answer("Let me check that. Veridis owes AED 8,400.") == "Veridis owes AED 8,400."
    normal = "Veridis owes AED 8,400 on one invoice.\n\nFigures are from the MIS as at 23 Nov 2026."
    assert clean_answer(normal) == normal
    assert clean_answer("<think>hmm</think>\nAnswer.") == "Answer."


def test_threshold_numbers_are_not_flagged():
    answer = "Two quotes are over 700 days old and several are more than 300 days old; one is AED 9,999."
    assert unverified_numbers(answer, ['{"rows": [[767], [726]]}']) == ["9,999"]


def test_clarification_question_scoring():
    q = GoldenQuestion(id="q3", question="how much does Veridus owe?", expect_clarification=True)
    asks = AgentResponse(answer="Which one do you mean: Veridis Advisors or Veridas Foundation?", steps=2)
    r = score_answer(q, asks)
    assert r.passed and not any(c.name == "states data date" for c in r.checks)
    no_ask = AgentResponse(answer="Veridis owes AED 8,400.", steps=2)
    assert score_answer(q, no_ask).passed is False
