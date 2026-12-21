"""Code-computed client insights for the briefing: billing by service and "points to raise".

Everything here is plain Python over rows already fetched by `BusinessTools`. The LLM never
computes these numbers or decides these rules; it only puts them into words.
"""

from __future__ import annotations

import datetime as dt
import decimal
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

# ---------------------------------------------------------------- config


@dataclass
class RevenueConfig:
    """Where line-level billing comes from (admin-written, see business_tools.yaml `revenue:`)."""

    view: str = ""
    # Trusted SQL fragment. Every `?` is bound to the client id.
    client_filter: str = ""
    invoice_column: str = "InvoiceNo"
    date_column: str = "InvoiceDate"
    service_column: str = "ServiceDescription"
    category_column: str = "RevenueCategory"
    amount_column: str = "NetAmountLocal"
    vat_column: str = "VATAmount"
    rate_column: str = "RateToLocal"
    doc_kind_column: str = "DocKind"
    # DocKind values that are credit notes. Their amounts are made negative if stored positive.
    credit_kinds: list[str] = field(default_factory=lambda: ["Credit Memo", "Credit Note", "CreditMemo", "Credit"])
    max_rows: int = 5000
    top_services: int = 12

    @property
    def enabled(self) -> bool:
        return bool(self.view and self.client_filter)

    def columns(self) -> list[str]:
        cols = [self.invoice_column, self.date_column, self.service_column, self.category_column,
                self.amount_column, self.vat_column, self.rate_column, self.doc_kind_column]
        return [c for c in cols if c]

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "RevenueConfig":
        d = d or {}
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class FlagConfig:
    """Thresholds for the rule-based points to raise (business_tools.yaml `flags:`)."""

    enabled: bool = True
    old_invoice_days: int = 180          # unpaid this long -> collection point
    small_invoice_max: float = 1000.0    # an unpaid invoice at or under this amount (local) ...
    small_invoice_days: int = 90         # ... and overdue this long -> "easy to clear"
    stale_quote_days: int = 180          # open quotes older than this
    recurring_min_months: int = 3        # a service billed in this many distinct months is recurring
    recurring_max_gap_days: int = 100    # only monthly/quarterly patterns can "stop"
    recurring_stopped_factor: float = 2.0  # stopped if silent for factor x the usual gap
    concentration_share: float = 0.5     # one service >= this share of fees
    max_flags: int = 8

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "FlagConfig":
        d = d or {}
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


# ---------------------------------------------------------------- helpers


def _num(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, decimal.Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _date(value: Any) -> dt.date | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.datetime.fromisoformat(str(value)).date()
    except ValueError:
        return None


def _get(row: dict[str, Any], *names: str, default: Any = None) -> Any:
    """First present column among `names` (case-insensitive)."""
    lower = {k.lower(): v for k, v in row.items()}
    for n in names:
        if n.lower() in lower:
            return lower[n.lower()]
    return default


def _money(x: float) -> str:
    return f"AED {x:,.2f}".replace(".00", "")


def _fmt_day(d: dt.date | None) -> str:
    return f"{d.day} {d:%b %Y}" if d else ""


def _clean(text: Any, limit: int = 80) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= limit else t[: limit - 1] + "…"


def _category(raw: Any) -> str:
    t = str(raw or "").lower()
    if "fee" in t:
        return "fees"
    if "disb" in t:
        return "disbursements"
    return "other"


# ---------------------------------------------------------------- revenue


def analyse_revenue(rows: Iterable[dict[str, Any]], cfg: RevenueConfig) -> dict[str, Any]:
    """Group billing lines by service. Returns a briefing section plus helper maps.

    Output keys:
      section          -> {"key": "revenue", ...} ready for the briefing
      invoice_services -> {invoice_no: {"services": [...], "net_local": x, "vat_local": y}}
      recurring        -> list of recurring services (also inside section["recurring"])
      all_services     -> every service row (the section shows only the top ones)
    """
    credit = {k.lower() for k in cfg.credit_kinds}
    by_service: dict[tuple[str, str], dict[str, Any]] = {}
    totals = {"fees": 0.0, "disbursements": 0.0, "other": 0.0}
    invoices: dict[str, dict[str, Any]] = {}
    dates: list[dt.date] = []

    for r in rows:
        inv = str(_get(r, cfg.invoice_column, default="") or "").strip()
        day = _date(_get(r, cfg.date_column))
        service = _clean(_get(r, cfg.service_column)) or "(no service name)"
        cat = _category(_get(r, cfg.category_column))
        amount = _num(_get(r, cfg.amount_column))
        rate = _num(_get(r, cfg.rate_column)) or 1.0
        vat = _num(_get(r, cfg.vat_column)) * rate
        kind = str(_get(r, cfg.doc_kind_column, default="") or "").strip().lower()
        if kind in credit and amount > 0:
            amount, vat = -amount, -vat

        totals[cat] += amount
        if day:
            dates.append(day)

        s = by_service.setdefault((service, cat), {"invoices": set(), "net": 0.0, "days": []})
        s["net"] += amount
        if inv:
            s["invoices"].add(inv)
        if day and amount > 0:
            s["days"].append(day)

        if inv:
            i = invoices.setdefault(inv, {"services": [], "net_local": 0.0, "vat_local": 0.0})
            if service not in i["services"]:
                i["services"].append(service)
            i["net_local"] += amount
            i["vat_local"] += vat

    service_rows = []
    recurring = []
    for (service, cat), s in by_service.items():
        months = sorted({(d.year, d.month) for d in s["days"]})
        days = sorted(set(s["days"]))
        service_rows.append({
            "Service": service,
            "Category": cat,
            "NetLocal": round(s["net"], 2),
            "Documents": len(s["invoices"]),
            "MonthsBilled": len(months),
            "FirstBilled": days[0].isoformat() if days else None,
            "LastBilled": days[-1].isoformat() if days else None,
        })
        if len(months) >= 2:
            firsts = sorted({dt.date(y, m, 1) for y, m in months})
            gaps = [(b - a).days for a, b in zip(firsts, firsts[1:])]
            recurring.append({
                "service": service,
                "category": cat,
                "months_billed": len(months),
                "typical_gap_days": int(statistics.median(gaps)),
                "last_billed": days[-1].isoformat(),
                "net_local": round(s["net"], 2),
            })

    service_rows.sort(key=lambda x: -abs(x["NetLocal"]))
    recurring.sort(key=lambda x: -x["net_local"])
    shown = service_rows[: cfg.top_services]
    total = sum(totals.values())

    section = {
        "key": "revenue",
        "title": "What we billed, by service",
        "status": "ok" if service_rows else "empty",
        "kpis": {
            "total_net_local": round(total, 2),
            "fees_net_local": round(totals["fees"], 2),
            "disbursements_net_local": round(totals["disbursements"], 2),
            "other_net_local": round(totals["other"], 2),
            "documents": len(invoices),
            "first_invoice": min(dates).isoformat() if dates else None,
            "last_invoice": max(dates).isoformat() if dates else None,
        },
        "rows": shown,
        "rows_shown": len(shown),
        "rows_total": len(service_rows),
        "recurring": recurring,
    }
    for i in invoices.values():
        i["net_local"] = round(i["net_local"], 2)
        i["vat_local"] = round(i["vat_local"], 2)
    return {"section": section, "invoice_services": invoices, "recurring": recurring,
            "all_services": service_rows}


def enrich_debt_rows(debt_section: dict[str, Any] | None, invoice_services: dict[str, dict[str, Any]],
                     doc_columns: tuple[str, ...] = ("DocumentNo", "NavDocumentNo")) -> int:
    """Add a `Service` column to unpaid-invoice rows. Returns how many rows were matched."""
    if not debt_section or not debt_section.get("rows"):
        return 0
    matched = 0
    for row in debt_section["rows"]:
        doc = str(_get(row, *doc_columns, default="") or "").strip()
        info = invoice_services.get(doc)
        row["Service"] = "; ".join(info["services"]) if info else ""
        matched += bool(info)
    return matched


# ---------------------------------------------------------------- flags


def compute_flags(sections: dict[str, dict[str, Any]], revenue: dict[str, Any] | None,
                  as_at: dt.date, cfg: FlagConfig) -> list[dict[str, str]]:
    """Rule-based points to raise. Each flag: {severity, code, point}. Highest severity first.

    `sections` maps briefing section key -> section dict (debt, tasks, wip, quotations, ...).
    `revenue` is the output of `analyse_revenue` (or None when billing lines are not configured).
    """
    if not cfg.enabled:
        return []
    revenue = revenue or {}
    recurring = revenue.get("recurring") or []
    all_services = revenue.get("all_services") or []
    revenue_kpis = (revenue.get("section") or {}).get("kpis") or {}
    flags: list[dict[str, str]] = []

    def add(severity: str, code: str, point: str):
        flags.append({"severity": severity, "code": code, "point": point})

    # --- unpaid invoices
    debt = sections.get("debt") or {}
    for r in debt.get("rows") or []:
        days = int(_num(_get(r, "DaysOverdue")))
        amount = _num(_get(r, "RemainingAmountLCY", "RemainingAmount"))
        doc = _get(r, "DocumentNo", "NavDocumentNo", default="")
        service = _get(r, "Service", default="")
        what = f" ({service})" if service else ""
        if amount <= 0:
            continue
        if 0 < amount <= cfg.small_invoice_max and days > cfg.small_invoice_days:
            add("medium", "small_old_invoice",
                f"{doc}{what} is only {_money(amount)} but {days} days overdue: easy to clear.")
        elif days > cfg.old_invoice_days:
            add("high", "old_invoice", f"{doc}{what}: {_money(amount)} unpaid and {days} days overdue.")

    # --- recurring billing that stopped
    for rec in recurring:
        last = _date(rec.get("last_billed"))
        gap = int(rec.get("typical_gap_days") or 0)
        if not last or rec.get("months_billed", 0) < cfg.recurring_min_months or not gap:
            continue
        if gap > cfg.recurring_max_gap_days:
            continue
        silent = (as_at - last).days
        if silent > max(cfg.recurring_stopped_factor * gap, 45):
            add("high", "recurring_stopped",
                f"'{rec['service']}' was billed every ~{gap} days ({rec['months_billed']} months) "
                f"until {_fmt_day(last)}, and not since ({silent} days). Has the service stopped, "
                f"or has it not been billed?")

    # --- tasks due but nothing unbilled
    tasks = sections.get("tasks") or {}
    wip = sections.get("wip") or {}
    due = [t for t in tasks.get("rows") or []
           if _num(_get(t, "DaysPastDue")) > 0 or _num(_get(t, "InReminderWindow")) == 1]
    if due and wip.get("status") == "empty":
        add("medium", "tasks_without_wip",
            f"{len(due)} open task(s) are due or overdue, but there are no unbilled charges. "
            f"If the work was done, the charges may not have been raised yet.")

    # --- visa cancellation billed while a visa task is still open
    open_visa = [t for t in tasks.get("rows") or [] if "visa" in str(_get(t, "TaskType", default="")).lower()]
    cancelled = [r for r in all_services if "visa" in r["Service"].lower() and "cancel" in r["Service"].lower()]
    if open_visa and cancelled:
        c = cancelled[0]
        add("medium", "cancellation_vs_open_task",
            f"'{c['Service']}' was billed (last {_fmt_day(_date(c.get('LastBilled')))}), but "
            f"{len(open_visa)} visa task(s) are still open. If someone left, close their task.")

    # --- old open quotes
    quotes = sections.get("quotations") or {}
    old = [r for r in quotes.get("rows") or []
           if _num(_get(r, "DaysOpen")) > cfg.stale_quote_days or _num(_get(r, "IsStale")) == 1]
    for r in old[:3]:
        add("low", "stale_quote",
            f"Quote {_get(r, 'ChargeHeaderID', default='')} '{_clean(_get(r, 'HeaderDescription'), 60)}' "
            f"({_money(_num(_get(r, 'NetValueLocal')))}) has been open {int(_num(_get(r, 'DaysOpen')))} days.")

    # --- one service is most of the fees
    fees = _num(revenue_kpis.get("fees_net_local"))
    if fees > 0:
        top = max((r for r in all_services if r.get("Category") == "fees"),
                  key=lambda r: r["NetLocal"], default=None)
        if top and top["NetLocal"] / fees >= cfg.concentration_share and top["MonthsBilled"] >= 1:
            add("info", "fee_concentration",
                f"'{top['Service']}' is {top['NetLocal'] / fees:.0%} of fees ({_money(top['NetLocal'])}).")

    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    flags.sort(key=lambda f: order.get(f["severity"], 9))
    return flags[: cfg.max_flags]


def flags_section(flags: list[dict[str, str]]) -> dict[str, Any]:
    rows = [{"Severity": f["severity"], "Point": f["point"]} for f in flags]
    return {
        "key": "flags",
        "title": "Points to raise",
        "status": "ok" if rows else "empty",
        "kpis": {},
        "rows": rows,
        "rows_shown": len(rows),
        "rows_total": len(rows),
    }
