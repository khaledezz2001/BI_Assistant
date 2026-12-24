"""Tests for company structure sections, line-level billing detail and clear client matches."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from bi_mcp.business_tools import BusinessConfig, BusinessTools, ClientSource, Section
from bi_mcp.client_insights import FlagConfig, RevenueConfig, analyse_revenue, compute_flags, enrich_debt_rows, service_label
from bi_mcp.sql_guard import validate_sql

AS_AT = dt.date(2026, 12, 22)
CLIENTS = [
    ("1703", "Veridis Advisors L.L.C-FZ (UAE)"), ("1781", "Veridas Foundation (UAE)"),
    ("1621", "SMX CIRCULAR ECONOMY FZCO (UAE-DMCC)"), ("1", "G M A TRADING BUSINESS DMCC (UAE-DMCC)"),
    ("2", "G M A GENERAL TRADING L.L.C (UAE-ML)"), ("1314", "Sucaba Strategic Consulting - FZCO (UAE)"),
]


@pytest.mark.parametrize("text,label", [
    ("Payslip fee - Jul 2026", "Payslip fee"), ("Payslip fee for August 2026", "Payslip fee"),
    ("Payslip fee July", "Payslip fee"), ("Payslip fee for the month of July 2026", "Payslip fee"),
    ("Payslip fee (Jul-26)", "Payslip fee"), ("VAT filing Q3 2026", "VAT filing"),
    ("Representative services 04/06/2026 - 03/12/2026", "Representative services"),
    ("Marketing support", "Marketing support"), ("Visa of Employee", "Visa of Employee"), ("2026", "2026"),
])
def test_service_label(text, label):
    assert service_label(text) == label


def _rows():
    def r(inv, day, group, line, cat, net):
        return {"InvoiceNo": inv, "InvoiceDate": day, "ServiceDescription": group, "LineDescription": line,
                "RevenueCategory": cat, "NetAmountLocal": net, "VATAmount": 0, "RateToLocal": 1, "DocKind": "Invoice"}
    names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul"]
    rows = [r(f"P{i}", f"2026-{i:02d}-28", "Consultancy fee", f"Payslip fee - {m} 2026", "Fee", 300)
            for i, m in enumerate(names, 1)]
    rows += [r(f"D{i}", f"2026-{i:02d}-10", "Out of pocket fees", "Courier", "Disbursement", 50) for i in range(1, 6)]
    rows.append(r("R1", "2026-12-04", "Consultancy fee", "Representative services", "Fee", 27000))
    return rows


def _cfg():
    return RevenueConfig(view="RevenueLine", client_filter="ClientCode = ?", line_column="LineDescription")


def test_line_detail_brings_back_the_stopped_fee_and_not_the_disbursements():
    a = analyse_revenue(_rows(), _cfg())
    assert [r["Service"] for r in a["section"]["rows"]] == ["Representative services", "Payslip fee", "Courier"]
    assert a["section"]["groups"][0] == {"Group": "Consultancy fee", "Category": "fees", "NetLocal": 29100.0}
    stopped = [f["point"] for f in compute_flags({}, a, AS_AT, FlagConfig()) if f["code"] == "recurring_stopped"]
    assert len(stopped) == 1 and "Payslip fee" in stopped[0] and "28 Jul 2026" in stopped[0]
    debt = {"rows": [{"DocumentNo": "P7"}]}
    enrich_debt_rows(debt, a["invoice_services"])
    assert debt["rows"][0]["Service"] == "Consultancy fee: Payslip fee - Jul 2026"


def test_structure_licence_and_visa_flags():
    sections = {
        "structure": {"rows": [{"ActiveShareholders": 1, "ActiveUBOs": 0}]},
        "structure_issues": {"rows": [{"Exception": "Open UBO % not 100"}, {"Exception": "Open UBO % not 100"}]},
        "licences": {"rows": [{"LicenceNumber": "A1", "NextRenewalDue": "2026-12-01", "DaysToRenewal": -21},
                              {"LicenceNumber": "A2", "NextRenewalDue": "2027-04-18", "DaysToRenewal": 117},
                              {"LicenceNumber": "A3", "NextRenewalDue": None, "DaysToRenewal": None}]},
        "visas": {"rows": [{"DaysToExpiry": -3}, {"DaysToExpiry": 20}, {"DaysToExpiry": 400}]},
    }
    points = {f["code"]: f["point"] for f in compute_flags(sections, None, AS_AT, FlagConfig())}
    assert set(points) == {"no_ubo", "structure_issue", "licence_renewal", "visa_expiry"}
    assert "2 records" in points["structure_issue"] and "A1" in points["licence_renewal"]
    assert "1 already expired and 1 expiring within 60 days" in points["visa_expiry"]


@pytest.mark.parametrize("term,expected", [
    ("Veridis Advisers", "1703"), ("Veridis", "1703"), ("smx circular economy", "1621"), ("Sucaba", "1314"),
    ("1621", "1621"), ("Veridus", None), ("trading", None), ("GMA Trading", None), ("Falcon Trading", None), ("ab", None),
])
def test_best_match(term, expected):
    best = BusinessTools._best_match(term, CLIENTS)
    assert (best[0] if best else None) == expected


def test_section_with_two_client_columns_binds_both(executor):
    sec = Section(key="visas", title="V", view="Task", client_column="A", alt_client_column="B", columns=["C"], where="D = 1")
    cfg = BusinessConfig(client_sources=[ClientSource("StatementAccount", "CustomerNo", "CustomerName")], sections=[sec])
    tools = BusinessTools(cfg, executor)
    for sql in tools.build_section_sql(sec):
        assert "([A] = ? OR [B] = ?) AND (D = 1)" in sql
        validate_sql(sql)
    tools.get_client_briefing("C001")
    assert [c[1] for c in executor.calls if "[Task]" in c[0]] [0] == ("C001", "C001")


@pytest.mark.parametrize("name", ["business_tools.yaml", "business_tools.example.yaml"])
def test_shipped_config_builds_sql_the_guard_accepts(name, executor):
    cfg = BusinessConfig.load(Path(__file__).parents[1] / "catalog" / name)
    keys = [s.key for s in cfg.sections]
    assert keys[:3] == ["overview", "ownership", "officers"] and len(keys) == len(set(keys))
    tools = BusinessTools(cfg, executor)
    for sec in cfg.sections:
        for sql in tools.build_section_sql(sec):
            validate_sql(sql)
    sql, n = tools.build_revenue_sql()
    assert n == 1 and validate_sql(sql).tables
