"""CLI for the BI Assistant: `bi-agent check-llm | ask | brief | chat | eval`."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .config import PROJECT_ROOT, VALID_PROVIDERS, load_agent_settings
from .orchestrator import BIAgent, ToolTrace


def _print_trace(t: ToolTrace) -> None:
    status = "ERR" if t.is_error else "OK "
    args_str = json.dumps(t.arguments, ensure_ascii=False)
    print(f"  [tool {status}] {t.name}({args_str})  [{t.elapsed_ms} ms]")


async def _cmd_check_llm(agent: BIAgent) -> int:
    print(
        f"Testing vLLM tool calling [{agent.settings.llm_provider}] at "
        f"{agent.settings.llm_base_url} (model={agent.settings.llm_model})..."
    )
    try:
        res = await agent.check_llm()
    except Exception as e:
        print(f"[FAIL] Could not reach vLLM: {e}")
        return 1
    if res["ok"]:
        print(f"[PASS] Structured tool call received in {res['elapsed_ms']} ms: {res['tool_calls']}")
        return 0
    print(f"[FAIL] No valid tool call returned ({res['elapsed_ms']} ms).")
    print(f"       content: {res['content'][:300]}")
    print("       Check --enable-auto-tool-choice and --tool-call-parser in scripts/start_vllm.sh.")
    return 1


async def _cmd_ask(agent: BIAgent, question: str, verbose: bool) -> int:
    res = await agent.ask(question, on_tool=_print_trace if verbose else None)
    print(f"\n{res.answer}\n")
    if verbose:
        print(f"({res.steps} step(s), {len(res.tool_calls)} tool call(s), {res.elapsed_ms} ms)")
    return 0


async def _cmd_brief(agent: BIAgent, query: str | None, client_id: str | None, formats: tuple[str, ...]) -> int:
    res = await agent.generate_briefing(client_query=query, client_id=client_id, export_formats=formats)
    if res.status == "ambiguous":
        print(res.message)
        for c in res.candidates:
            print(f"  - {c['client_id']}: {c['client_name']} (score {c['score']})")
        return 2
    if res.status != "ok":
        print(f"[{res.status.upper()}] {res.message}")
        return 1

    client = res.data.get("client", {})
    print(f"\nClient Briefing: {client.get('client_name')} ({client.get('client_id')})")
    print("-" * 60)
    print(res.narrative.get("executive_summary", ""))
    actions = res.narrative.get("recommended_actions") or []
    if actions:
        print("\nRecommended next actions:")
        for a in actions:
            print(f"  * {a}")
    print("\nGenerated files:")
    for fmt, path in res.files.items():
        print(f"  - {fmt.upper()}: {path}")
    print(f"\nDone in {res.elapsed_ms} ms.")
    return 0


async def _cmd_chat(agent: BIAgent, verbose: bool) -> int:
    print(
        f"BI Assistant chat (provider={agent.settings.llm_provider}, "
        f"model={agent.settings.llm_model}, mcp={agent.settings.mcp_url})"
    )
    print("Type 'exit' or Ctrl+C to quit. Tip: use '/brief <client name>' for a Word/PDF briefing.\n")
    history: list[dict[str, str]] = []
    while True:
        try:
            user_input = input("You> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye.")
            return 0
        if not user_input:
            continue
        if user_input.lower() in {"exit", "quit", "/exit", "/quit"}:
            return 0
        if user_input.lower().startswith("/brief "):
            await _cmd_brief(agent, user_input[7:].strip(), None, ("docx", "pdf"))
            continue
        res = await agent.ask(user_input, history=history, on_tool=_print_trace if verbose else None)
        print(f"\nAssistant> {res.answer}\n")
        history.append({"role": "user", "content": user_input})
        history.append({"role": "assistant", "content": res.answer})
        if len(history) > 12:
            history = history[-12:]


async def _cmd_eval(agent: BIAgent, golden_path: Path, only: list[str] | None, out_dir: Path) -> int:
    from .evals import load_golden, run_eval, summarize, write_report

    golden = load_golden(golden_path)
    print(f"Running {len(only) if only else len(golden.questions)} golden question(s) from {golden_path} "
          f"[{agent.settings.llm_provider} · {agent.settings.llm_model}]\n")

    def show(r):
        mark = "PASS" if r.passed else "FAIL"
        print(f"{mark}  {r.id:<32} score {r.score:>4.0%}  steps {r.steps}  {r.elapsed_ms / 1000:5.1f}s")
        if r.error:
            print(f"      error: {r.error}")
        for c in r.checks:
            if not c.passed:
                tag = " (known gap)" if c.known_gap else ""
                print(f"      - missed: {c.name}{tag}")
        if r.unverified_numbers:
            print(f"      ! numbers not in any tool result: {', '.join(r.unverified_numbers)}")

    results, as_at = await run_eval(agent, golden, only=only, on_result=show)
    data_as_at = (as_at or {}).get("as_at", "unknown")
    meta = {
        "provider": agent.settings.llm_provider,
        "model": agent.settings.llm_model,
        "golden_file": str(golden_path),
        "facts_written_for": golden.snapshot_as_at or "unspecified",
        "data_as_at": data_as_at,
    }
    if golden.snapshot_as_at and data_as_at != "unknown" and golden.snapshot_as_at != data_as_at:
        print(f"\n! Data is as at {data_as_at}, but the golden facts were written for {golden.snapshot_as_at}. "
              "Amount and days-overdue checks may fail because the data changed.")
    summary = summarize(results)
    print("\nSummary: " + "  ".join(f"{k}={v}" for k, v in summary.items()))
    json_path, md_path = write_report(results, out_dir, meta)
    print(f"Report: {md_path}\n        {json_path}")
    return 0 if summary["passed"] == summary["questions"] else 1


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-p",
        "--provider",
        choices=VALID_PROVIDERS,
        default=argparse.SUPPRESS,
        help="LLM backend to use: 'local' (local vLLM) or 'runpod' (RunPod vLLM). Overrides LLM_PROVIDER.",
    )

    p = argparse.ArgumentParser(prog="bi-agent", description="MIS BI Assistant (Qwen + MCP)", parents=[common])
    p.add_argument("-q", "--quiet", action="store_true", help="Hide tool-call trace")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check-llm", parents=[common], help="Verify vLLM endpoint and tool-call parsing")

    p_ask = sub.add_parser("ask", parents=[common], help="Ask a single ad-hoc business question")
    p_ask.add_argument("question")

    p_brief = sub.add_parser("brief", parents=[common], help="Generate a client briefing (Word/PDF)")
    p_brief.add_argument("client", nargs="?", help="Client name (fuzzy match)")
    p_brief.add_argument("--client-id", help="Exact client ID (skips search)")
    p_brief.add_argument("--format", default="docx,pdf", help="Comma-separated formats: docx,pdf")

    sub.add_parser("chat", parents=[common], help="Interactive chat session")

    p_eval = sub.add_parser("eval", parents=[common], help="Score the agent on the golden questions")
    p_eval.add_argument("--file", default=str(PROJECT_ROOT / "evals" / "golden.yaml"), help="Golden questions YAML")
    p_eval.add_argument("--only", help="Comma-separated question ids to run")
    p_eval.add_argument("--out", default=str(PROJECT_ROOT / "evals" / "results"), help="Report folder")

    args = p.parse_args(argv)
    try:
        settings = load_agent_settings(provider=getattr(args, "provider", None))
    except ValueError as e:
        print(f"[CONFIG ERROR] {e}", file=sys.stderr)
        return 2
    agent = BIAgent(settings)
    verbose = not args.quiet

    if args.cmd == "check-llm":
        return asyncio.run(_cmd_check_llm(agent))
    if args.cmd == "ask":
        return asyncio.run(_cmd_ask(agent, args.question, verbose))
    if args.cmd == "brief":
        fmts = tuple(f.strip().lower() for f in args.format.split(",") if f.strip())
        return asyncio.run(_cmd_brief(agent, args.client, args.client_id, fmts))
    if args.cmd == "chat":
        return asyncio.run(_cmd_chat(agent, verbose))
    if args.cmd == "eval":
        only = [x.strip() for x in args.only.split(",")] if args.only else None
        return asyncio.run(_cmd_eval(agent, Path(args.file), only, Path(args.out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
