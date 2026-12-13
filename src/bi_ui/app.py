"""Streamlit chat UI for the BI Assistant (briefings are requested in the chat).

Run:  streamlit run src/bi_ui/app.py     (or: bi-ui)
Needs `bi-mcp serve` and an LLM backend (vLLM or RunPod) running.
"""

from __future__ import annotations

import asyncio
import html
import json
from pathlib import Path

import streamlit as st

from bi_agent.config import load_agent_settings
from bi_agent.orchestrator import BIAgent

st.set_page_config(page_title="BI Assistant", page_icon="📊", layout="wide", initial_sidebar_state="collapsed")
CSS = (Path(__file__).with_name("style.css")).read_text(encoding="utf-8")
st.markdown(f"<style>{CSS}</style>", unsafe_allow_html=True)

def run(coro):
    return asyncio.run(coro)


def new_agent() -> BIAgent:
    # Fresh agent per request: asyncio.run() makes a new event loop each time, and a cached
    # AsyncOpenAI client stays bound to the old (closed) loop -> "Event loop is closed".
    return BIAgent(load_agent_settings())  # backend comes from LLM_PROVIDER in .env


try:
    new_agent()
except ValueError as e:
    st.error(str(e))
    st.stop()

# ------------------------------------------------------------------ chat
AVATAR = ":material/auto_awesome:"


def pills(tools) -> str:
    out = []
    for t in tools or []:
        args = html.escape(json.dumps(t.arguments, ensure_ascii=False))
        out.append(
            f'<span class="pill{" err" if t.is_error else ""}"><i></i><span>{html.escape(t.name)}({args})</span>'
            f"<small>{t.elapsed_ms} ms</small></span>"
        )
    return f'<div class="pills">{"".join(out)}</div>' if out else ""


def show(role: str, content: str, tools=None) -> None:
    with st.chat_message(role, avatar=AVATAR if role == "assistant" else None):
        if tools:
            st.markdown(pills(tools), unsafe_allow_html=True)
        st.markdown(content)


SUGGESTIONS = [
    ("📄 Brief me on a client", "I have a meeting with a client today. Can you brief me on them?"),
    ("⏰ How many tasks are overdue?", "How many open tasks are overdue right now?"),
    ("💰 Clients with the highest debt", "Which clients have the highest overdue debt?"),
    ("📑 Quotations older than 180 days", "Which open quotations are older than 180 days?"),
]

cfg = load_agent_settings()
st.markdown(
    f'<div class="topbar"><div class="logo">✦</div><div><h1>BI Assistant</h1><p>Ask your MIS data in plain language</p></div>'
    f'<div class="status"><i></i>{html.escape(cfg.llm_provider)} · {html.escape(cfg.llm_model)}</div></div>',
    unsafe_allow_html=True,
)

messages = st.session_state.setdefault("messages", [])
if not messages:
    st.markdown(
        '<div class="hero"><h2>Hello, what would you like to know?</h2>'
        '<p>Sales, debt, quotations, tasks and renewals, straight from the MIS database.</p></div>',
        unsafe_allow_html=True,
    )
    cols = st.columns(2)
    for i, (title, prompt) in enumerate(SUGGESTIONS):
        if cols[i % 2].button(title, key=f"sg{i}"):
            st.session_state["pending"] = prompt
            st.rerun()
for m in messages:
    show(m["role"], m["content"], m.get("tools"))

question = st.chat_input("Ask about sales, debt, tasks, quotes...") or st.session_state.pop("pending", None)
if question:
    show("user", question)
    history = [{"role": m["role"], "content": m["content"]} for m in messages][-12:]
    with st.chat_message("assistant", avatar=AVATAR):
        with st.spinner("Thinking..."):
            try:
                res = run(new_agent().ask(question, history=history))
                answer, tools = res.answer, res.tool_calls
            except Exception as e:
                answer, tools = f"⚠️ Error: {e}", []
        if tools:
            st.markdown(pills(tools), unsafe_allow_html=True)
        st.markdown(answer)
    messages.append({"role": "user", "content": question})
    messages.append({"role": "assistant", "content": answer, "tools": tools})
