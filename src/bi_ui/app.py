"""Streamlit UI for the BI Assistant: chat + client briefings.

Run:  streamlit run src/bi_ui/app.py     (or: bi-ui)
Needs `bi-mcp serve` and an LLM backend (vLLM or RunPod) running.
"""

from __future__ import annotations

import asyncio
import html
import json

import pandas as pd
import streamlit as st

from bi_agent.config import load_agent_settings
from bi_agent.orchestrator import BIAgent

st.set_page_config(page_title="BI Assistant", page_icon="📊", layout="wide", initial_sidebar_state="collapsed")
CSS = """
<style>
[data-testid=stSidebar],[data-testid=stSidebarCollapsedControl],[data-testid=stToolbar],footer{display:none}
.block-container{max-width:860px;padding-top:1.5rem}
/* messages: no card, Gemini-like */
[data-testid=stChatMessage]{background:transparent;padding:.4rem 0;gap:.8rem}
/* user: right-aligned grey bubble, no avatar */
[data-testid=stChatMessage]:has([data-testid=stChatMessageAvatarUser]){flex-direction:row-reverse}
[data-testid=stChatMessage]:has([data-testid=stChatMessageAvatarUser]) [data-testid=stChatMessageAvatarUser]{display:none}
[data-testid=stChatMessage]:has([data-testid=stChatMessageAvatarUser]) [data-testid=stChatMessageContent]{
  flex:0 1 auto;max-width:75%;background:#f0f4f9;color:#1f1f1f;border-radius:22px;padding:.7rem 1.1rem}
/* assistant: sparkle avatar, plain text */
[data-testid=stChatMessageAvatarAssistant]{background:transparent;color:#4285f4}
/* tool-call pills */
.pills{display:flex;flex-wrap:wrap;gap:.4rem;margin-bottom:.6rem}
.pill{display:inline-flex;align-items:center;gap:.45rem;background:#f0f4f9;border-radius:999px;
  padding:.2rem .75rem;font:500 .78rem ui-monospace,monospace;color:#444;max-width:100%}
.pill i{width:.5rem;height:.5rem;border-radius:50%;background:#1e8e3e;display:inline-block}
.pill.err i{background:#d93025}
.pill small{color:#777;background:#e3e8ef;border-radius:999px;padding:0 .5rem;font-size:.72rem}
/* input: rounded pill */
[data-testid=stChatInput]{border-radius:28px}
[data-testid=stChatInput] textarea{font-size:1rem}
</style>
"""
st.markdown(CSS, unsafe_allow_html=True)

MIME = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}


def run(coro):
    return asyncio.run(coro)


@st.cache_resource
def get_agent(provider: str) -> BIAgent:
    return BIAgent(load_agent_settings(provider=provider))


try:
    agent = get_agent(load_agent_settings().llm_provider)  # backend comes from LLM_PROVIDER in .env
except ValueError as e:
    st.error(str(e))
    st.stop()

chat_tab, brief_tab = st.tabs(["💬 Ask a question", "📄 Client briefing"])

# ------------------------------------------------------------------ chat
AVATAR = ":material/auto_awesome:"


def pills(tools) -> str:
    out = []
    for t in tools or []:
        args = html.escape(json.dumps(t.arguments, ensure_ascii=False))
        out.append(
            f'<span class="pill{" err" if t.is_error else ""}"><i></i>{html.escape(t.name)}({args})'
            f"<small>{t.elapsed_ms} ms</small></span>"
        )
    return f'<div class="pills">{"".join(out)}</div>' if out else ""


def show(role: str, content: str, tools=None) -> None:
    with st.chat_message(role, avatar=AVATAR if role == "assistant" else None):
        if tools:
            st.markdown(pills(tools), unsafe_allow_html=True)
        st.markdown(content)


with chat_tab:
    messages = st.session_state.setdefault("messages", [])
    if not messages:
        st.markdown("<h2 style='text-align:center;margin:3rem 0 1rem;color:#444'>Hello, what would you like to know?</h2>", unsafe_allow_html=True)
    for m in messages:
        show(m["role"], m["content"], m.get("tools"))

    if question := st.chat_input("Ask about sales, debt, tasks, quotes..."):
        show("user", question)
        history = [{"role": m["role"], "content": m["content"]} for m in messages][-12:]
        with st.chat_message("assistant", avatar=AVATAR):
            with st.spinner("Thinking..."):
                try:
                    res = run(agent.ask(question, history=history))
                    answer, tools = res.answer, res.tool_calls
                except Exception as e:
                    answer, tools = f"⚠️ Error: {e}", []
            if tools:
                st.markdown(pills(tools), unsafe_allow_html=True)
            st.markdown(answer)
        messages.append({"role": "user", "content": question})
        messages.append({"role": "assistant", "content": answer, "tools": tools})

# ------------------------------------------------------------------ briefing
def render_briefing(res) -> None:
    client = res.data.get("client", {})
    st.subheader(f"{client.get('client_name')} ({client.get('client_id')})")
    st.info(res.narrative.get("executive_summary", ""))
    actions = res.narrative.get("recommended_actions") or []
    if actions:
        st.markdown("**Recommended actions**\n" + "\n".join(f"- {a}" for a in actions))
    highlights = res.narrative.get("section_highlights") or {}
    for sec in res.data.get("sections", []):
        with st.expander(f"{sec['title']}  ·  {sec.get('status')}", expanded=sec.get("status") == "ok"):
            if highlights.get(sec["key"]):
                st.caption(highlights[sec["key"]])
            if sec.get("status") == "ok":
                kpis = {k: v for k, v in (sec.get("kpis") or {}).items() if k != "row_count"}
                if kpis:
                    for col, (k, v) in zip(st.columns(len(kpis)), kpis.items()):
                        col.metric(k.replace("_", " ").title(), f"{v:,.2f}" if isinstance(v, float) else v)
                st.dataframe(pd.DataFrame(sec.get("rows") or []), use_container_width=True, hide_index=True)
                if sec.get("rows_total", 0) > sec.get("rows_shown", 0):
                    st.caption(f"Showing {sec['rows_shown']} of {sec['rows_total']} rows.")
            else:
                st.write(sec.get("note") or sec.get("error") or "No data.")
    cols = st.columns(max(len(res.files), 1))
    for col, (fmt, path) in zip(cols, res.files.items()):
        col.download_button(f"⬇️ Download {fmt.upper()}", path.read_bytes(), file_name=path.name, mime=MIME.get(fmt, "application/octet-stream"))
    if "pdf" not in res.files:
        st.caption("PDF not generated (LibreOffice not installed). Word file is available.")


def generate(query: str | None, client_id: str | None) -> None:
    with st.spinner("Fetching data and writing briefing (can take a minute)..."):
        try:
            st.session_state["brief"] = run(agent.generate_briefing(client_query=query, client_id=client_id))
        except Exception as e:
            st.session_state["brief"] = None
            st.error(f"Error: {e}")


with brief_tab:
    with st.form("brief_form"):
        name = st.text_input("Client name (typos are OK)")
        submitted = st.form_submit_button("Generate briefing", type="primary")
    if submitted and name.strip():
        generate(name.strip(), None)

    res = st.session_state.get("brief")
    if res is not None:
        if res.status == "ambiguous":
            st.warning("Several clients match. Pick one:")
            for c in res.candidates:
                if st.button(f"{c['client_name']} ({c['client_id']}) · score {c['score']}", key=f"c{c['client_id']}"):
                    generate(None, str(c["client_id"]))
                    st.rerun()
        elif res.status != "ok":
            st.error(res.message)
        else:
            render_briefing(res)
