"""An answer with figures needs a database lookup behind it."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bi_agent.config import AgentSettings
from bi_agent.orchestrator import NO_DATA_ANSWER, BIAgent
from bi_agent.verify import has_new_figures, unverified_numbers
from bi_mcp.business_tools import BusinessConfig, BusinessTools, Report
from bi_mcp.client_insights import service_label
from bi_mcp.server import build_server

FAKE = "There are 14 open tasks that are overdue.\n\n| T-2026-001 | 15 Oct 2026 | 68 | Apex Trading LLC |"


class LLM:
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kw):
        self.requests.append({"tool_choice": kw["tool_choice"], "messages": list(kw["messages"])})
        a = self.answers.pop(0)
        calls = [] if isinstance(a, str) else [SimpleNamespace(
            id="c", function=SimpleNamespace(name=a[0], arguments=json.dumps(a[1])))]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=a if isinstance(a, str) else "", tool_calls=calls))])


@pytest.fixture
def ask(settings, executor, catalog, business, tmp_path):
    async def run(*answers, history=None):
        llm = LLM(*answers)
        server = build_server(settings, executor=executor, catalog=catalog, business=business)
        agent = BIAgent(AgentSettings(reports_out_dir=tmp_path), llm_client=llm, mcp_target=server)
        return await agent.ask("How many open tasks are overdue right now?", history=history), llm
    return run


async def test_invented_answer_forces_a_lookup(ask):
    res, llm = await ask(FAKE, ("list_views", {}), "I found the views, but no count.")
    assert [r["tool_choice"] for r in llm.requests] == ["auto", "required", "auto"]
    assert res.answer == "I found the views, but no count."
    assert not any("T-2026-001" in str(m.get("content")) for m in llm.requests[1]["messages"])


async def test_invented_answer_is_never_shown(ask):
    res, _ = await ask(FAKE, FAKE)
    assert res.answer == NO_DATA_ANSWER


async def test_claim_without_figures_is_not_trusted_either(ask):
    res, llm = await ask("There are no overdue tasks.", "There are no overdue tasks.")
    assert res.answer == NO_DATA_ANSWER and llm.requests[1]["tool_choice"] == "required"


async def test_plain_reply_and_follow_up_need_no_lookup(ask):
    res, llm = await ask("Hello! What would you like to know?")
    assert res.answer.startswith("Hello") and len(llm.requests) == 1
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "ACME owes AED 8,400 on 2 invoices."}]
    res, llm = await ask("Yes: AED 8,400 on 2 invoices.", history=history)
    assert len(llm.requests) == 1 and "8,400" in res.answer


def test_codes_and_small_figures():
    assert unverified_numbers("Invoice AD2600282 and T-2026-001", ['["AD2600282"]']) == ["T-2026-001"]
    assert has_new_figures("14 tasks", ["how many tasks?"]) and not has_new_figures("AED 8,400", ["8400"])


def test_label_keeps_end_to_end():
    assert service_label("End-to-end management, legal drafting") == "End-to-end management, legal drafting"
    assert service_label("Orient Insurance Premium - commencing 1 Jun 2026") == "Orient Insurance Premium"


def test_report_amounts_and_default_limit(executor):
    executor.on(r"RefreshStatus", ["AsAtDate"], [["2026-12-22"]])
    executor.on(r"FROM rpt\.OpenQuote", ["ClientName", "ValueAED"], [["A", 18656.365], ["B", 19950], ["C", None]])
    rep = Report(key="q", title="Q", sql="SELECT ClientName, ValueAED FROM rpt.OpenQuote WHERE DaysOpen > ?", default_limit=2)
    r = BusinessTools(BusinessConfig(reports=[rep]), executor).get_report("q")
    assert [x["ValueAED"] for x in r["rows"]] in (["18,656.37", "19,950"], ["18,656.36", "19,950"])
    assert r["rows_total"] == 3


def test_bold_text_does_not_hide_a_match():
    from bi_agent.evals import normalize
    from bi_mcp.business_tools import BusinessConfig as C
    officers = next(s for s in C.load(Path(__file__).parents[1] / "catalog" / "business_tools.yaml").sections if s.key == "officers")
    assert officers.kpis["people"] == "COUNT(DISTINCT EntityName)"
    assert "open quotes: none" in normalize("**Open quotes:** none.")
