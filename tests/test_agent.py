"""End-to-end  tests of the BI Agent orchestrator against an in-process MCP server."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from docx import Document

from bi_agent.config import AgentSettings, load_agent_settings
from bi_agent.orchestrator import BIAgent, _parse_json_object
from bi_mcp.server import build_server


def _tool_call(call_id: str, name: str, args: dict):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


def _response(content: str = "", tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class FakeLLM:
    """Scripted async OpenAI-compatible client that replays pre-configured responses."""

    def __init__(self, responses: list):
        self._responses = list(responses)
        self.requests: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        assert self._responses, "FakeLLM ran out of scripted responses"
        return self._responses.pop(0)


@pytest.fixture
def mcp_server(settings, executor, catalog, business):
    return build_server(settings, executor=executor, catalog=catalog, business=business)


async def test_check_llm_pass_and_fail(tmp_path):
    agent_ok = BIAgent(
        AgentSettings(reports_out_dir=tmp_path),
        llm_client=FakeLLM([_response(tool_calls=[_tool_call("c1", "ping_mis", {"message": "hello"})])]),
    )
    res = await agent_ok.check_llm()
    assert res["ok"] is True

    agent_bad = BIAgent(
        AgentSettings(reports_out_dir=tmp_path),
        llm_client=FakeLLM([_response(content="Sure, I will ping it.")]),
    )
    res_bad = await agent_bad.check_llm()
    assert res_bad["ok"] is False


async def test_ask_multi_step_and_sql_retry(mcp_server, executor, tmp_path):
    executor.on(r"SUM\(RemainingAmount\)", ["total"], [[1500.5]])
    llm = FakeLLM([
        # Step 1: model tries a forbidden schema -> MCP guard rejects it
        _response(tool_calls=[_tool_call("c1", "run_query", {"sql": "SELECT * FROM stg.Units"})]),
        # Step 2: model reads error and queries rpt.StatementAccount instead
        _response(tool_calls=[_tool_call("c2", "run_query", {"sql": "SELECT SUM(RemainingAmount) AS total FROM rpt.StatementAccount"})]),
        # Step 3: final answer
        _response(content="Total remaining amount is 1,500.50."),
    ])
    agent = BIAgent(AgentSettings(reports_out_dir=tmp_path), llm_client=llm, mcp_target=mcp_server)
    res = await agent.ask("What is the total remaining amount?")

    assert "1,500.50" in res.answer
    assert res.steps == 3
    assert len(res.tool_calls) == 2
    assert res.tool_calls[0].is_error is True
    assert res.tool_calls[1].is_error is False
    # Second request should have received the guard rejection as a tool message
    tool_msgs = [m for m in llm.requests[1]["messages"] if m.get("role") == "tool"]
    assert tool_msgs and "Query rejected" in tool_msgs[0]["content"]


async def test_generate_briefing_end_to_end(mcp_server, tmp_path):
    narrative_json = json.dumps({
        "executive_summary": "ACME Trading LLC has 1,500.50 in outstanding debt across 2 invoices and no active tasks.",
        "section_highlights": {
            "debt": "Two open invoices totaling 1,500.50.",
            "quotations": "No quotations view configured.",
            "tasks": "No open tasks.",
        },
        "recommended_actions": [
            "Follow up on INV-1 (1,000.50) due 2026-10-01.",
            "Confirm payment schedule for INV-2 (500.00).",
        ],
    })
    llm = FakeLLM([_response(content=f"<think>checking</think>\n```json\n{narrative_json}\n```")])
    agent = BIAgent(AgentSettings(reports_out_dir=tmp_path), llm_client=llm, mcp_target=mcp_server)

    res = await agent.generate_briefing(client_query="acme trading", export_formats=("docx",))
    assert res.status == "ok"
    assert "docx" in res.files and res.files["docx"].exists()
    assert res.narrative["recommended_actions"][0].startswith("Follow up on INV-1")

    # Verify the generated .docx contains exact DB numbers & narrative
    doc = Document(str(res.files["docx"]))
    full_text = "\n".join(p.text for p in doc.paragraphs)
    table_text = "\n".join(c.text for t in doc.tables for r in t.rows for c in r.cells)
    assert "ACME Trading LLC" in full_text
    assert "Follow up on INV-1" in full_text
    assert "1,500.50" in table_text
    assert "INV-1" in table_text


async def test_generate_briefing_not_found(mcp_server, tmp_path):
    agent = BIAgent(AgentSettings(reports_out_dir=tmp_path), llm_client=FakeLLM([]), mcp_target=mcp_server)
    res = await agent.generate_briefing(client_query="ZZZ Nonexistent Co", export_formats=("docx",))
    assert res.status == "not_found"


def test_parse_json_object_handles_think_and_fences():
    raw = '<think>reasoning...</think>\n```json\n{"executive_summary": "ok"}\n```'
    assert _parse_json_object(raw) == {"executive_summary": "ok"}
    assert _parse_json_object("not json") is None


def test_load_agent_settings_provider_switching(monkeypatch, tmp_path):
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")
    for var in (
        "LLM_PROVIDER", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL",
        "LOCAL_LLM_BASE_URL", "LOCAL_LLM_API_KEY", "LOCAL_LLM_MODEL",
        "RUNPOD_ENDPOINT_ID", "RUNPOD_BASE_URL", "RUNPOD_API_KEY", "RUNPOD_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen3.5-9b-local")
    monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "abc123xyz")
    monkeypatch.setenv("RUNPOD_API_KEY", "rp_test_secret")
    monkeypatch.setenv("RUNPOD_MODEL", "qwen3.5-9b")

    # Default -> local
    s_local = load_agent_settings(env_file=empty_env)
    assert s_local.llm_provider == "local"
    assert s_local.llm_base_url == "http://127.0.0.1:8000/v1"
    assert s_local.llm_api_key == "EMPTY"
    assert s_local.llm_model == "qwen3.5-9b-local"

    # CLI override -> runpod (Serverless URL built from RUNPOD_ENDPOINT_ID)
    s_runpod = load_agent_settings(env_file=empty_env, provider="runpod")
    assert s_runpod.llm_provider == "runpod"
    assert s_runpod.llm_base_url == "https://api.runpod.ai/v2/abc123xyz/openai/v1"
    assert s_runpod.llm_api_key == "rp_test_secret"
    assert s_runpod.llm_model == "qwen3.5-9b"

    # RUNPOD_BASE_URL takes precedence over RUNPOD_ENDPOINT_ID (e.g. Pod proxy)
    monkeypatch.setenv("RUNPOD_BASE_URL", "https://pod1-8000.proxy.runpod.net/v1")
    s_pod = load_agent_settings(env_file=empty_env, provider="runpod")
    assert s_pod.llm_base_url == "https://pod1-8000.proxy.runpod.net/v1"

    # Missing RunPod API key fails fast
    monkeypatch.delenv("RUNPOD_API_KEY")
    with pytest.raises(ValueError, match="RUNPOD_API_KEY"):
        load_agent_settings(env_file=empty_env, provider="runpod")

    # Unknown provider fails fast
    with pytest.raises(ValueError, match="Unsupported LLM_PROVIDER"):
        load_agent_settings(env_file=empty_env, provider="invalid")
