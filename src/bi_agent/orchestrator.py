"""Orchestrator connecting Qwen 3.5 9B (OpenAI-compatible vLLM API) to the MIS MCP server."""

from __future__ import annotations

import datetime as dt
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import Client
from openai import AsyncOpenAI

from bi_reports.renderer import render_briefing_files

from .config import AgentSettings, load_agent_settings
from .prompts import BRIEFING_NARRATIVE_PROMPT, CORRECTION_PROMPT, USE_TOOL_PROMPT, build_system_prompt
from .verify import has_new_figures, unverified_numbers

NO_DATA_ANSWER = "I could not get this from the database, so I have no answer to give. Please ask again."

AS_AT_SQL = (
    "SELECT TOP 1 AsAtDate, LastRefreshed, StatusLine "
    "FROM rpt.RefreshStatus ORDER BY LastRefreshed DESC"
)


@dataclass
class ToolTrace:
    name: str
    arguments: dict[str, Any]
    is_error: bool
    elapsed_ms: int
    preview: str
    output: str = field(default="", repr=False)  # full tool output (used by the eval harness)


@dataclass
class AgentResponse:
    answer: str
    tool_calls: list[ToolTrace] = field(default_factory=list)
    steps: int = 0
    elapsed_ms: int = 0
    as_at: dict[str, Any] | None = None


@dataclass
class BriefingResult:
    status: str  # ok | not_found | ambiguous | error
    message: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    narrative: dict[str, Any] = field(default_factory=dict)
    files: dict[str, Path] = field(default_factory=dict)
    elapsed_ms: int = 0


def mcp_tools_to_openai(tools: list[Any]) -> list[dict[str, Any]]:
    """Convert MCP Tool objects into OpenAI function-calling tool definitions."""
    out: list[dict[str, Any]] = []
    for t in tools:
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {"type": "object", "properties": {}}
        out.append(
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description or "",
                    "parameters": schema,
                },
            }
        )
    return out


def _result_to_text(result: Any) -> str:
    data = getattr(result, "structured_content", None)
    if data is not None and not getattr(result, "is_error", False):
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        return json.dumps(data, ensure_ascii=False, default=str)
    parts = [getattr(c, "text", str(c)) for c in getattr(result, "content", [])]
    return "\n".join(parts) if parts else "{}"


def _result_to_dict(result: Any) -> dict[str, Any]:
    data = getattr(result, "structured_content", None)
    if data is not None:
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        if isinstance(data, dict):
            return data
    raw = _result_to_text(result)
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"result": parsed}
    except json.JSONDecodeError:
        return {"text": raw}


def _fmt_date(value: Any) -> str:
    """'2026-11-23' or '2026-11-23T16:00:00' -> '23 Nov 2026' (or '23 Nov 2026 16:00')."""
    if not value:
        return ""
    text = str(value)
    try:
        d = dt.datetime.fromisoformat(text)
    except ValueError:
        return text
    if "T" in text or " " in text.strip():
        return f"{d.day} {d:%b %Y %H:%M}"
    return f"{d.day} {d:%b %Y}"


async def fetch_as_at(mcp_client: Any) -> dict[str, Any] | None:
    """Read the data date from rpt.RefreshStatus. Best effort: returns None on any failure."""
    try:
        res = await mcp_client.call_tool("run_query", {"sql": AS_AT_SQL, "max_rows": 1})
    except Exception:
        return None
    if getattr(res, "is_error", False):
        return None
    data = _result_to_dict(res)
    cols, rows = data.get("columns") or [], data.get("rows") or []
    if not rows:
        return None
    row = dict(zip(cols, rows[0]))
    return {
        "as_at": _fmt_date(row.get("AsAtDate")),
        "last_refreshed": _fmt_date(row.get("LastRefreshed")),
        "status": row.get("StatusLine") or "",
    }


_NARRATION = re.compile(
    r"\b(let me|i now have|i(?:'ll| will) (?:now )?(?:present|provide|show|summari[sz]e|format|list|give)"
    r"|now i(?:'ll| will)|here is a clear)\b",
    re.IGNORECASE,
)
_NARRATION_SENTENCE = re.compile(
    r"^\s*(?:let me|now let me|i now have|i(?:'ll| will) (?:now )?(?:present|provide|show|summari[sz]e|format|list|give)"
    r"|now i(?:'ll| will))\b[^.!?\n]*[.!?]?\s*",
    re.IGNORECASE,
)


def clean_answer(text: str) -> str:
    """Remove model narration ("Let me present this clearly...") from a final answer.

    If the first paragraph is narration and more text follows, drop that paragraph (the real
    answer restates its content). Otherwise strip narration sentences at the start of paragraphs.
    """
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()
    paras = re.split(r"\n\s*\n", text)
    if len(paras) > 1 and _NARRATION.search(paras[0]) and len(paras[0]) < 300:
        paras = paras[1:]
    cleaned = []
    for para in paras:
        while True:
            new = _NARRATION_SENTENCE.sub("", para, count=1)
            if new == para:
                break
            para = new
        if para.strip():
            cleaned.append(para)
    return "\n\n".join(cleaned).strip() or text


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    # Strip optional markdown code fences or <think>...</think> blocks
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = json.loads(text[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


class BIAgent:
    """Runs Qwen 3.5 9B against the MIS MCP server."""

    def __init__(
        self,
        settings: AgentSettings | None = None,
        llm_client: Any | None = None,
        mcp_target: Any | None = None,
    ):
        self.settings = settings or load_agent_settings()
        self.llm = llm_client or AsyncOpenAI(
            base_url=self.settings.llm_base_url,
            api_key=self.settings.llm_api_key,
        )
        # Can be a URL string (Streamable HTTP) or an in-process MCPServer (for tests)
        self.mcp_target = mcp_target if mcp_target is not None else self.settings.mcp_url

    def _extra_body(self, enable_thinking: bool | None = None) -> dict[str, Any]:
        flag = self.settings.llm_enable_thinking if enable_thinking is None else enable_thinking
        return {"chat_template_kwargs": {"enable_thinking": flag}}

    async def check_llm(self) -> dict[str, Any]:
        """Verify vLLM is reachable AND returns valid structured tool calls."""
        probe_tools = [
            {
                "type": "function",
                "function": {
                    "name": "ping_mis",
                    "description": "Ping the MIS server with a message.",
                    "parameters": {
                        "type": "object",
                        "properties": {"message": {"type": "string"}},
                        "required": ["message"],
                    },
                },
            }
        ]
        t0 = time.perf_counter()
        resp = await self.llm.chat.completions.create(
            model=self.settings.llm_model,
            messages=[
                {"role": "system", "content": "You must call the ping_mis tool when asked to ping."},
                {"role": "user", "content": "Please ping the MIS server with message 'hello'."},
            ],
            tools=probe_tools,
            tool_choice="auto",
            temperature=0.0,
            max_tokens=256,
            extra_body=self._extra_body(False),
        )
        ms = int((time.perf_counter() - t0) * 1000)
        msg = resp.choices[0].message
        calls = msg.tool_calls or []
        return {
            "ok": bool(calls and calls[0].function.name == "ping_mis"),
            "model": self.settings.llm_model,
            "elapsed_ms": ms,
            "tool_calls": [
                {"name": c.function.name, "arguments": c.function.arguments} for c in calls
            ],
            "content": msg.content or "",
        }

    async def ask(
        self,
        question: str,
        history: list[dict[str, Any]] | None = None,
        on_tool: Any | None = None,
    ) -> AgentResponse:
        """Answer a natural-language question using MCP tools."""
        t0 = time.perf_counter()
        traces: list[ToolTrace] = []
        corrected = False
        force_tool = False

        async with Client(self.mcp_target) as mcp_client:
            mcp_tools = (await mcp_client.list_tools()).tools
            openai_tools = mcp_tools_to_openai(mcp_tools)
            as_at = await fetch_as_at(mcp_client)

            messages: list[dict[str, Any]] = [{"role": "system", "content": build_system_prompt(as_at)}]
            if history:
                messages.extend(history)
            messages.append({"role": "user", "content": question})

            for step in range(1, self.settings.agent_max_steps + 1):
                resp = await self.llm.chat.completions.create(
                    model=self.settings.llm_model,
                    messages=messages,
                    tools=openai_tools,
                    tool_choice="required" if force_tool else "auto",
                    temperature=self.settings.llm_temperature,
                    max_tokens=self.settings.llm_max_tokens,
                    extra_body=self._extra_body(),
                )
                msg = resp.choices[0].message
                tool_calls = msg.tool_calls or []

                if not tool_calls:
                    answer = clean_answer(msg.content or "")
                    sources = [question, json.dumps(as_at or {}), *(str(h.get("content") or "") for h in history or []),
                               *(t.output for t in traces)]
                    looked_up = any(not t.is_error for t in traces)
                    figures = not looked_up and has_new_figures(answer, sources)
                    # "There are no overdue tasks" is just as invented when nothing was looked up.
                    claim = not looked_up and not history and "?" not in answer and (
                        len(answer) > 60 or re.search(r"\b(no|none|nothing|zero)\b", answer, re.I))
                    if figures or claim:
                        # Business facts without a successful lookup are invented. Never show them.
                        if not force_tool and step < self.settings.agent_max_steps:
                            force_tool = True
                            messages.append({"role": "user", "content": USE_TOOL_PROMPT})
                            continue
                        answer = NO_DATA_ANSWER
                    wrong = unverified_numbers(answer, sources)
                    if wrong and not corrected and step < self.settings.agent_max_steps:
                        corrected = True  # one chance to fix figures that are not in the data
                        messages.append({"role": "assistant", "content": answer})
                        messages.append({"role": "user", "content": CORRECTION_PROMPT.format(numbers=", ".join(wrong))})
                        continue
                    if wrong:
                        answer += (f"\n\n**Check before using:** these figures could not be matched to the "
                                   f"database: {', '.join(wrong)}.")
                    return AgentResponse(
                        answer=answer,
                        tool_calls=traces,
                        steps=step,
                        elapsed_ms=int((time.perf_counter() - t0) * 1000),
                        as_at=as_at,
                    )

                force_tool = False
                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments,
                                },
                            }
                            for tc in tool_calls
                        ],
                    }
                )

                for tc in tool_calls:
                    t_call = time.perf_counter()
                    try:
                        args = json.loads(tc.function.arguments) if tc.function.arguments else {}
                    except json.JSONDecodeError as e:
                        tool_out = f"Invalid JSON arguments for {tc.function.name}: {e}"
                        is_err = True
                        args = {}
                    else:
                        result = await mcp_client.call_tool(tc.function.name, args)
                        is_err = bool(getattr(result, "is_error", False))
                        tool_out = _result_to_text(result)

                    call_ms = int((time.perf_counter() - t_call) * 1000)
                    trace = ToolTrace(
                        name=tc.function.name,
                        arguments=args,
                        is_error=is_err,
                        elapsed_ms=call_ms,
                        preview=tool_out[:180],
                        output=tool_out,
                    )
                    traces.append(trace)
                    if on_tool:
                        on_tool(trace)

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": tool_out,
                        }
                    )

            return AgentResponse(
                answer="Stopped after reaching the maximum number of tool-calling steps without a final answer.",
                tool_calls=traces,
                steps=self.settings.agent_max_steps,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                as_at=as_at,
            )

    async def generate_briefing(
        self,
        client_query: str | None = None,
        client_id: str | None = None,
        export_formats: tuple[str, ...] = ("docx", "pdf"),
        out_dir: Path | None = None,
    ) -> BriefingResult:
        """Deterministic data fetch -> LLM narrative -> Word/PDF report."""
        t0 = time.perf_counter()
        async with Client(self.mcp_target) as mcp_client:
            resolved_id = client_id
            if not resolved_id:
                if not client_query:
                    return BriefingResult(status="error", message="Provide client_query or client_id.")
                search_res = await mcp_client.call_tool("search_client", {"name": client_query, "limit": 5})
                if search_res.is_error:
                    return BriefingResult(status="error", message=_result_to_text(search_res))
                search_data = _result_to_dict(search_res)
                if search_data.get("status") == "not_configured":
                    return BriefingResult(status="error", message=search_data.get("message", "Not configured"))
                candidates = search_data.get("candidates") or []
                if not candidates:
                    return BriefingResult(
                        status="not_found",
                        message=f"No client matched '{client_query}'.",
                    )
                top = candidates[0]
                second = candidates[1] if len(candidates) > 1 else None
                if second and not search_data.get("best_match"):
                    return BriefingResult(
                        status="ambiguous",
                        message="Multiple clients match. Pick one and pass --client-id.",
                        candidates=candidates,
                    )
                resolved_id = str(top["client_id"])

            brief_res = await mcp_client.call_tool("get_client_briefing", {"client_id": resolved_id})
            if brief_res.is_error:
                return BriefingResult(status="error", message=_result_to_text(brief_res))
            brief_data = _result_to_dict(brief_res)
            if brief_data.get("status") != "ok":
                return BriefingResult(
                    status="error",
                    message=brief_data.get("message", f"Briefing failed: {brief_data.get('status')}"),
                    data=brief_data,
                )
            as_at = await fetch_as_at(mcp_client)
            if as_at:
                brief_data["as_at"] = as_at["as_at"]

        narrative = await self._write_briefing_narrative(brief_data)
        target_dir = out_dir or self.settings.reports_out_dir
        files = render_briefing_files(brief_data, narrative, target_dir, formats=export_formats)
        return BriefingResult(
            status="ok",
            data=brief_data,
            narrative=narrative,
            files=files,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )

    async def _write_briefing_narrative(self, brief_data: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps(brief_data, ensure_ascii=False, default=str)
        resp = await self.llm.chat.completions.create(
            model=self.settings.llm_model,
            messages=[
                {"role": "system", "content": BRIEFING_NARRATIVE_PROMPT},
                {"role": "user", "content": f"Client briefing data:\n{payload}"},
            ],
            temperature=self.settings.llm_temperature,
            max_tokens=self.settings.llm_max_tokens,
            extra_body=self._extra_body(False),
        )
        raw = resp.choices[0].message.content or ""
        parsed = _parse_json_object(raw)
        if parsed:
            return {
                "executive_summary": str(parsed.get("executive_summary", "")).strip(),
                "section_highlights": dict(parsed.get("section_highlights") or {}),
                "recommended_actions": [str(a) for a in (parsed.get("recommended_actions") or [])],
            }
        return {
            "executive_summary": raw.strip() or "Executive summary unavailable.",
            "section_highlights": {},
            "recommended_actions": [],
        }
