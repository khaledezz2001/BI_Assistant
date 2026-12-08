"""Tests for the Word/PDF briefing renderer."""

from __future__ import annotations

from docx import Document

from bi_reports.renderer import render_briefing_docx


def test_render_briefing_docx_all_statuses(tmp_path):
    brief_data = {
        "status": "ok",
        "client": {"client_id": "1042", "client_name": "Delta Services LLC"},
        "sections": [
            {
                "key": "debt",
                "title": "Outstanding debt & overdue payments",
                "status": "ok",
                "kpis": {"row_count": 2, "total_outstanding_lcy": 12500.75},
                "rows": [
                    {"DocumentNo": "INV-100", "RemainingAmountLCY": 10000.0},
                    {"DocumentNo": "INV-101", "RemainingAmountLCY": 2500.75},
                ],
                "rows_shown": 2,
                "rows_total": 5,
            },
            {"key": "tasks", "title": "Active tasks", "status": "empty", "kpis": {}, "rows": []},
            {"key": "renewals", "title": "Renewals", "status": "not_available", "note": "Not configured"},
            {"key": "wip", "title": "WIP", "status": "error", "error": "Timeout"},
        ],
    }
    narrative = {
        "executive_summary": "Delta Services LLC has 12,500.75 outstanding.",
        "section_highlights": {"debt": "Two largest invoices shown."},
        "recommended_actions": ["Request payment on INV-100."],
    }

    out = render_briefing_docx(brief_data, narrative, tmp_path / "out.docx")
    assert out.exists()

    doc = Document(str(out))
    body = "\n".join(p.text for p in doc.paragraphs)
    cells = "\n".join(c.text for t in doc.tables for r in t.rows for c in r.cells)

    assert "Delta Services LLC" in body
    assert "Showing top 2 of 5 total records." in body
    assert "No active records for this client." in body
    assert "Not configured" in body
    assert "Timeout" in body
    assert "12,500.75" in cells
    assert "INV-100" in cells
