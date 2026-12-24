"""Tests for figure checking, company-wide reports, payslip grouping and eval errors."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bi_agent.config import AgentSettings
from bi_agent.evals import GoldenQuestion, GoldenSet, describe_error, run_eval, score_answer
from bi_agent.orchestrator import AgentResponse, BIAgent, ToolTrace
from bi_agent.verify import unverified_numbers
from bi_mcp.business_tools import BusinessConfig, BusinessTools
from bi_mcp.catalog import Catalog
from bi_mcp.client_insights import (FlagConfig, RevenueConfig, analyse_revenue, compute_flags,
                                    fill_share_percentages, flags_section)
from bi_mcp.server import build_server

ROOT = Path(__file__).parents[1]
CONFIG = ROOT / "catalog" / "business_tools.yaml"


# ---------------------------------------------------------------- figure check


def test_unverified_numbers_rules():
    src = ['{"net": 88630.0, "debt": -155648.78}']
    assert unverified_numbers("Fees AED 88,630, debt AED 155,648.78 or AED 155,649", src) == []
    assert unverified_numbers("Fees AED 90,960", src) == ["90,960"]
    assert unverified_numbers("over 700 days, in 2026, 12 tasks", src) == []
    assert unverified_numbers("over AED 90,961", src) == ["90,961"]


class _LLM:
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kw):
        self.requests.append([dict(m) for m in kw["messages"]])
        a = self.answers.pop(0)
        calls = [] if isinstance(a, str) else [SimpleNamespace(
            id="c1", function=SimpleNamespace(name=a[0], arguments=json.dumps(a[1])))]
        msg = SimpleNamespace(content=a if isinstance(a, str) else "", tool_calls=calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def _agent(settings, executor, catalog, business, tmp_path, *answers):
    llm = _LLM(*answers)
    server = build_server(settings, executor=executor, catalog=catalog, business=business)
    return BIAgent(AgentSettings(reports_out_dir=tmp_path), llm_client=llm, mcp_target=server), llm


async def test_wrong_figure_is_corrected_once(settings, executor, catalog, business, tmp_path):
    agent, llm = _agent(settings, executor, catalog, business, tmp_path,
                        ("search_client", {"name": "acme"}), "They owe AED 90,960.", "I have no total for that.")
    res = await agent.ask("what do they owe?")
    assert res.answer == "I have no total for that." and res.steps == 3
    assert "90,960" in llm.requests[-1][-1]["content"]


async def test_wrong_figure_that_stays_gets_a_warning(settings, executor, catalog, business, tmp_path):
    agent, _ = _agent(settings, executor, catalog, business, tmp_path,
                      ("search_client", {"name": "acme"}), "AED 90,960.", "Still AED 90,960.")
    res = await agent.ask("what do they owe?")
    assert "Check before using" in res.answer and res.steps == 3


def test_eval_fails_an_invented_figure():
    q = GoldenQuestion(id="q", question="fees?", require_as_at=False)
    t = ToolTrace("x", {}, False, 1, "", output='{"fees": 88630}')
    assert score_answer(q, AgentResponse(answer="AED 88,630", tool_calls=[t])).passed
    assert not score_answer(q, AgentResponse(answer="AED 90,960", tool_calls=[t])).passed


async def test_crash_scores_zero_and_shows_the_cause():
    class Down:
        async def ask(self, question):
            raise ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("All connection attempts failed")])

    results, _ = await run_eval(Down(), GoldenSet([GoldenQuestion(id="a", question="hi")]))
    assert results[0].score == 0.0 and "start_all.sh" in results[0].error
    assert describe_error(ValueError("bad")) == "ValueError: bad"


# ---------------------------------------------------------------- billing


def test_payslip_count_and_wording_do_not_split_the_service():
    def line(m, n):
        name = dt.date(2026, m, 1).strftime("%B")
        return {"InvoiceNo": f"P{m}", "InvoiceDate": f"2026-{m:02d}-28", "ServiceDescription": "Consultancy fee",
                "LineDescription": f"monthly provider fee of {n} payslip{'s' if n > 1 else ''} in {name} 2026",
                "RevenueCategory": "Fee", "NetAmountLocal": 300, "DocKind": "Invoice"}
    cfg = RevenueConfig(view="R", client_filter="C = ?", line_column="LineDescription")
    a = analyse_revenue([line(m, 2 if m < 6 else 1) for m in range(1, 8)], cfg)
    assert len(a["all_services"]) == 1 and a["all_services"][0]["MonthsBilled"] == 7
    flags = compute_flags({}, a, dt.date(2026, 12, 22), FlagConfig())
    assert [f["code"] for f in flags] == ["recurring_stopped"]
    assert flags_section(flags)["rows"][0]["Topic"] == "billing"
    assert a["section"]["summary"].startswith("Total billed AED 2,100 excluding VAT = fees AED 2,100 + disbursements AED 0")


def test_share_percentage_is_filled_only_when_missing():
    own = {"rows": [{"Role": "Shareholder", "Shares": 50, "Percentage": None},
                    {"Role": "Shareholder", "Shares": 10, "Percentage": 7.0},
                    {"Role": "UBO", "Shares": None, "Percentage": None}]}
    fill_share_percentages(own, {"rows": [{"SharesHeld": 50}]})
    assert [r["Percentage"] for r in own["rows"]] == [100.0, 7.0, None]
    fill_share_percentages(None, None)


# ---------------------------------------------------------------- reports


def test_shipped_config_is_valid_against_the_real_catalog():
    assert BusinessConfig.load(CONFIG).validate(Catalog.load(ROOT / "catalog" / "views.yaml")) == []


@pytest.mark.parametrize("key,days,expected", [("overdue_tasks", None, 0), ("old_quotes", None, 180), ("old_quotes", 90, 90)])
def test_report_binds_min_days(executor, key, days, expected):
    executor.on(r"RefreshStatus", ["AsAtDate"], [["2026-12-22"]])
    executor.on(r"COUNT\(", ["n"], [[31]])
    executor.on(r"ORDER BY DaysOpen|ORDER BY DaysPastDue", ["ClientName"], [["A"], ["B"], ["C"]])
    r = BusinessTools(BusinessConfig.load(CONFIG), executor).get_report(key, days, limit=2)
    assert r["totals"] == {"n": 31} and r["rows_shown"] == 2 and r["rows_total"] == 3
    assert [p for s, p in executor.calls if "RefreshStatus" not in s] == [(expected,), (expected,)]


def test_unknown_report_lists_the_choices(executor):
    r = BusinessTools(BusinessConfig.load(CONFIG), executor).get_report("nope")
    assert r["status"] == "unknown_report" and len(r["available"]) == 3


async def test_report_tool_is_offered_only_when_configured(settings, executor, catalog, business):
    from mcp import Client
    async with Client(build_server(settings, executor=executor, catalog=catalog, business=BusinessConfig.load(CONFIG))) as c:
        assert "get_report" in {t.name for t in (await c.list_tools()).tools}
        assert (await c.call_tool("get_report", {"report": "nope"})).is_error is False
