"""Executive Word (.docx) and PDF briefing renderer.

All numbers, KPIs, and tables are written directly from `get_client_briefing` JSON
by Python code. Only narrative summaries and recommended actions come from the LLM.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Iterable

from docx import Document
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches, Pt, RGBColor

log = logging.getLogger("bi_reports")

_NAVY = RGBColor(0x1B, 0x36, 0x5D)
_MUTED = RGBColor(0x5A, 0x67, 0x72)
_HEADER_FILL = "1B365D"
_STRIPE_FILL = "F2F5F9"
_KPI_FILL = "E8EEF5"


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", text or "client").strip("_")
    return (s or "client")[:48]


def _fmt(val: Any) -> str:
    if val is None or val == "":
        return "—"
    if isinstance(val, bool):
        return "Yes" if val else "No"
    if isinstance(val, float):
        return f"{val:,.2f}"
    if isinstance(val, int):
        return f"{val:,}"
    return str(val)


def _pretty_label(key: str) -> str:
    return key.replace("_", " ").strip().title()


def _shade_cell(cell, hex_color: str) -> None:
    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{hex_color}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _set_cell_margins(cell, top=60, bottom=60, left=90, right=90) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tcMar.append(node)
    tcPr.append(tcMar)


def render_briefing_docx(
    brief_data: dict[str, Any],
    narrative: dict[str, Any],
    output_path: Path,
) -> Path:
    """Build a styled Word briefing document from structured data + LLM narrative."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()

    for section in doc.sections:
        section.top_margin = Inches(0.7)
        section.bottom_margin = Inches(0.7)
        section.left_margin = Inches(0.65)
        section.right_margin = Inches(0.65)

    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10)

    client = brief_data.get("client") or {}
    client_name = client.get("client_name") or "Unknown Client"
    client_id = client.get("client_id") or "—"
    generated_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # ---- Header
    title_p = doc.add_paragraph()
    title_run = title_p.add_run(f"Client Briefing — {client_name}")
    title_run.bold = True
    title_run.font.size = Pt(18)
    title_run.font.color.rgb = _NAVY

    meta_p = doc.add_paragraph()
    as_at = brief_data.get("as_at")
    as_at_part = f"   |   Data as at: {as_at}" if as_at else ""
    meta_run = meta_p.add_run(
        f"Client ID: {client_id}{as_at_part}   |   Generated: {generated_at}   |   Source: MIS (rpt.*)"
    )
    meta_run.font.size = Pt(9)
    meta_run.font.color.rgb = _MUTED

    # ---- Executive summary
    h_exec = doc.add_heading("Executive Summary", level=1)
    h_exec.runs[0].font.color.rgb = _NAVY
    summary_text = (narrative.get("executive_summary") or "").strip() or "No executive summary generated."
    doc.add_paragraph(summary_text)

    # ---- Recommended actions
    actions = narrative.get("recommended_actions") or []
    if actions:
        h_act = doc.add_heading("Recommended Next Actions", level=1)
        h_act.runs[0].font.color.rgb = _NAVY
        for act in actions:
            doc.add_paragraph(str(act), style="List Bullet")

    # ---- Data sections
    highlights = narrative.get("section_highlights") or {}
    for sec in brief_data.get("sections") or []:
        key = sec.get("key", "")
        title = sec.get("title") or _pretty_label(key)
        status = sec.get("status", "unknown")

        h = doc.add_heading(title, level=1)
        h.runs[0].font.color.rgb = _NAVY

        highlight = (highlights.get(key) or "").strip()
        if highlight:
            p_hi = doc.add_paragraph(highlight)
            p_hi.runs[0].italic = True

        if status == "not_available":
            p = doc.add_paragraph(f"Status: Not available — {sec.get('note') or 'No data source configured.'}")
            p.runs[0].font.color.rgb = _MUTED
            continue
        if status == "error":
            p = doc.add_paragraph(f"Status: Error retrieving data — {sec.get('error') or 'Unknown error'}")
            p.runs[0].font.color.rgb = RGBColor(0xB0, 0x00, 0x20)
            continue
        if status == "empty":
            p = doc.add_paragraph("Nothing to raise." if key == "flags" else "No active records for this client.")
            p.runs[0].font.color.rgb = _MUTED
            continue

        # KPI strip
        kpis = sec.get("kpis") or {}
        if kpis:
            kpi_items = list(kpis.items())
            kpi_tbl = doc.add_table(rows=2, cols=len(kpi_items))
            kpi_tbl.style = "Table Grid"
            for idx, (k, v) in enumerate(kpi_items):
                c_top = kpi_tbl.cell(0, idx)
                c_bot = kpi_tbl.cell(1, idx)
                _shade_cell(c_top, _KPI_FILL)
                _set_cell_margins(c_top)
                _set_cell_margins(c_bot)
                r_top = c_top.paragraphs[0].add_run(_pretty_label(k))
                r_top.bold = True
                r_top.font.size = Pt(8.5)
                r_top.font.color.rgb = _NAVY
                r_bot = c_bot.paragraphs[0].add_run(_fmt(v))
                r_bot.bold = True
                r_bot.font.size = Pt(10)
            doc.add_paragraph()

        # Detail table
        rows = sec.get("rows") or []
        if rows:
            cols = list(rows[0].keys())
            tbl = doc.add_table(rows=1 + len(rows), cols=len(cols))
            tbl.style = "Table Grid"
            for ci, col_name in enumerate(cols):
                cell = tbl.cell(0, ci)
                _shade_cell(cell, _HEADER_FILL)
                _set_cell_margins(cell)
                run = cell.paragraphs[0].add_run(col_name)
                run.bold = True
                run.font.size = Pt(8.5)
                run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            for ri, row in enumerate(rows, start=1):
                for ci, col_name in enumerate(cols):
                    cell = tbl.cell(ri, ci)
                    if ri % 2 == 0:
                        _shade_cell(cell, _STRIPE_FILL)
                    _set_cell_margins(cell)
                    run = cell.paragraphs[0].add_run(_fmt(row.get(col_name)))
                    run.font.size = Pt(8.5)

            shown = sec.get("rows_shown", len(rows))
            total = sec.get("rows_total", len(rows))
            if total > shown:
                note_p = doc.add_paragraph(f"Showing top {shown} of {total} total records.")
                note_p.runs[0].font.size = Pt(8.5)
                note_p.runs[0].font.color.rgb = _MUTED

    # ---- Footer note
    doc.add_paragraph()
    foot = doc.add_paragraph(
        "Data integrity note: All KPIs and data tables in this briefing are rendered directly "
        "from read-only MIS rpt.* query results. Narrative summaries and action items are AI-assisted."
    )
    foot.runs[0].font.size = Pt(8)
    foot.runs[0].font.color.rgb = _MUTED

    doc.save(str(output_path))
    return output_path


def convert_docx_to_pdf(docx_path: Path) -> Path | None:
    """Convert a .docx file to .pdf using LibreOffice headless, if available."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        log.warning("LibreOffice (soffice) not found; skipping PDF conversion.")
        return None
    proc = subprocess.run(
        [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(docx_path.parent), str(docx_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    pdf_path = docx_path.with_suffix(".pdf")
    if proc.returncode != 0 or not pdf_path.exists():
        log.warning("PDF conversion failed: %s", (proc.stderr or proc.stdout).strip())
        return None
    return pdf_path


def render_briefing_files(
    brief_data: dict[str, Any],
    narrative: dict[str, Any],
    out_dir: Path,
    formats: Iterable[str] = ("docx", "pdf"),
) -> dict[str, Path]:
    """Render requested formats ('docx', 'pdf') into out_dir and return {format: Path}."""
    requested = {f.lower().strip() for f in formats}
    client = brief_data.get("client") or {}
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    base = f"briefing_{_slug(str(client.get('client_id', 'id')))}_{_slug(str(client.get('client_name', '')))}_{stamp}"

    out: dict[str, Path] = {}
    docx_path = out_dir / f"{base}.docx"
    render_briefing_docx(brief_data, narrative, docx_path)
    if "docx" in requested:
        out["docx"] = docx_path
    if "pdf" in requested:
        pdf_path = convert_docx_to_pdf(docx_path)
        if pdf_path:
            out["pdf"] = pdf_path
        elif "docx" not in requested:
            # Keep docx as fallback if PDF couldn't be generated
            out["docx"] = docx_path
    return out
