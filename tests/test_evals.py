"""Tests for the eval harness, the data-date injection and the new prompts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bi_agent.config import AgentSettings, PROJECT_ROOT
from bi_agent.evals import (
    Check,
    GoldenQuestion,
    load_golden,
    normalize,
    run_eval,
    score_answer,
    summarize,
    unverified_numbers,
    write_report,
)
from bi_agent.orchestrator import AgentResponse, BIAgent, ToolTrace, _fmt_date
from bi_agent.prompts import build_system_prompt
from bi_mcp.catalog import Column, View
from bi_mcp.server import build_server

from types import SimpleNamespace


def _tool_call(call_id: str, name: str, args: dict):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def _response(content: str = "", tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class FakeLLM:
    def __init__(self, responses: list):
        self._responses = list(responses)
        self.requests: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        assert self._responses, "FakeLLM ran out of scripted responses"
        return self._responses.pop(0)


def _trace(name: str, output: str = "", is_error: bool = False) -> ToolTrace:
    return ToolTrace(name=name, arguments={}, is_error=is_error, elapsed_ms=1, preview=output[:180], output=output)


# ---------------------------------------------------------------- scoring


def test_normalize_ignores_case_spaces_and_thousands():
    assert normalize("AED  8,400 Owed") == "aed 8400 owed"
    assert normalize("1,234,567.50") == "1234567.50"


def test_unverified_numbers_flags_only_unknown_values():
    outputs = ['{"rows": [["AD2600282", 8400.0, 197]]}']
    answer = "Veridis owes AED 8,400 (197 days). Total billed AED 99,999 in 2026, 3 tasks."
    assert unverified_numbers(answer, outputs) == ["99,999"]


def test_score_answer_passes_and_tracks_known_gaps():
    q = GoldenQuestion(
        id="q1",
        question="what is outstanding?",
        must_include=[Check(["AD2600282"]), Check(["8,400"]), Check(["Opening Bank Account"], known_gap="later")],
        must_not_include=["status: empty"],
        expect_tools=["search_client"],
        max_steps=5,
    )
    res = AgentResponse(
        answer="Veridis owes AED 8400 on AD2600282. Figures are from the MIS as at 23 Nov 2026.",
        tool_calls=[_trace("search_client", '{"rows": [["AD2600282", 8400]]}')],
        steps=3,
    )
    r = score_answer(q, res)
    assert r.passed is True
    assert r.score == 1.0
    gap = [c for c in r.checks if c.known_gap]
    assert len(gap) == 1 and gap[0].passed is False


def test_score_answer_fails_on_jargon_missing_date_and_tools():
    q = GoldenQuestion(id="q", question="?", must_not_include=["status: empty"], expect_tools=["get_client_briefing"])
    res = AgentResponse(answer="Open quotes: Status: empty", tool_calls=[], steps=1)
    r = score_answer(q, res)
    failed = {c.name for c in r.checks if not c.passed}
    assert failed == {"excludes status: empty", "calls get_client_briefing", "states data date"}
    assert r.passed is False


def test_golden_file_loads():
    golden = load_golden(PROJECT_ROOT / "evals" / "golden.yaml")
    ids = [q.id for q in golden.questions]
    assert "q1_outstanding_two_clients" in ids and len(ids) == len(set(ids))
    q1 = next(q for q in golden.questions if q.id == "q1_outstanding_two_clients")
    assert "status: empty" in q1.must_not_include  # defaults merged
    assert any("1703" in c.options for c in q1.must_include)


# ---------------------------------------------------------------- data date


def test_fmt_date():
    assert _fmt_date("2026-11-23") == "23 Nov 2026"
    assert _fmt_date("2026-11-23T16:05:00") == "23 Nov 2026 16:05"
    assert _fmt_date(None) == ""


def test_build_system_prompt_with_and_without_date():
    with_date = build_system_prompt({"as_at": "23 Nov 2026", "last_refreshed": "23 Nov 2026 16:05"})
    assert "as at 23 Nov 2026 (last refreshed 23 Nov 2026 16:05)" in with_date
    assert "{data_context}" not in with_date
    assert "could not be read" in build_system_prompt(None)


@pytest.fixture
def server_with_refresh(settings, executor, catalog, business):
    catalog.views["refreshstatus"] = View(
        name="RefreshStatus",
        columns=[Column("AsAtDate", "date", False), Column("LastRefreshed", "datetime2"), Column("StatusLine", "varchar")],
    )
    executor.on(r"FROM rpt\.RefreshStatus", ["AsAtDate", "LastRefreshed", "StatusLine"],
                [["2026-11-23", "2026-11-23T16:05:00", "OK"]])
    return build_server(settings, executor=executor, catalog=catalog, business=business)


async def test_ask_injects_data_date(server_with_refresh, tmp_path):
    llm = FakeLLM([_response(content="Which client do you mean? Data is as at 23 Nov 2026.")])
    agent = BIAgent(AgentSettings(reports_out_dir=tmp_path), llm_client=llm, mcp_target=server_with_refresh)
    res = await agent.ask("anything outstanding?")
    system = llm.requests[0]["messages"][0]["content"]
    assert "as at 23 Nov 2026" in system
    assert res.as_at["as_at"] == "23 Nov 2026"
    assert res.tool_calls == []  # the date lookup is not shown as a model tool call


async def test_ask_without_refresh_view_still_works(settings, executor, catalog, business, tmp_path):
    server = build_server(settings, executor=executor, catalog=catalog, business=business)
    llm = FakeLLM([_response(content="ok")])
    agent = BIAgent(AgentSettings(reports_out_dir=tmp_path), llm_client=llm, mcp_target=server)
    res = await agent.ask("hi")
    assert res.as_at is None
    assert "could not be read" in llm.requests[0]["messages"][0]["content"]


async def test_briefing_carries_data_date(server_with_refresh, tmp_path):
    narrative = json.dumps({"executive_summary": "ok", "section_highlights": {}, "recommended_actions": []})
    llm = FakeLLM([_response(content=narrative)])
    agent = BIAgent(AgentSettings(reports_out_dir=tmp_path), llm_client=llm, mcp_target=server_with_refresh)
    res = await agent.generate_briefing(client_query="acme trading", export_formats=("docx",))
    assert res.status == "ok"
    assert res.data["as_at"] == "23 Nov 2026"
    assert '"as_at": "23 Nov 2026"' in llm.requests[0]["messages"][1]["content"]


# ---------------------------------------------------------------- runner end to end


async def test_run_eval_end_to_end(server_with_refresh, tmp_path):
    golden_path = tmp_path / "golden.yaml"
    golden_path.write_text(
        """
snapshot_as_at: "23 Nov 2026"
defaults:
  must_not_include: ["status: empty"]
questions:
  - id: debt
    question: "What does ACME owe?"
    expect_tools: [search_client, get_client_briefing]
    must_include: ["INV-1", ["1,500.50", "1500.5"]]
""",
        encoding="utf-8",
    )
    llm = FakeLLM([
        _response(tool_calls=[_tool_call("c1", "search_client", {"name": "ACME"})]),
        _response(tool_calls=[_tool_call("c2", "get_client_briefing", {"client_id": "C001"})]),
        _response(content="ACME owes AED 1,500.50 on INV-1 and INV-2. Figures are as at 23 Nov 2026."),
    ])
    agent = BIAgent(AgentSettings(reports_out_dir=tmp_path), llm_client=llm, mcp_target=server_with_refresh)
    results, as_at = await run_eval(agent, load_golden(golden_path))

    assert as_at["as_at"] == "23 Nov 2026"
    assert results[0].passed, [c for c in results[0].checks if not c.passed]
    assert results[0].unverified_numbers == []
    assert summarize(results)["passed"] == 1

    json_path, md_path = write_report(results, tmp_path / "out", {"model": "fake"})
    assert "PASS · debt" in md_path.read_text(encoding="utf-8")
    assert json.loads(json_path.read_text(encoding="utf-8"))["summary"]["questions"] == 1


async def test_run_eval_survives_agent_crash(tmp_path):
    class Boom:
        async def ask(self, question):
            raise RuntimeError("LLM down")

    golden_path = tmp_path / "g.yaml"
    golden_path.write_text("questions:\n  - id: a\n    question: hi\n", encoding="utf-8")
    results, _ = await run_eval(Boom(), load_golden(golden_path))
    assert results[0].passed is False and "LLM down" in results[0].error
