"""Code-computed client insights for the briefing: billing by service and "points to raise".

Everything here is plain Python over rows already fetched by `BusinessTools`. The LLM never
computes these numbers or decides these rules; it only puts them into words.
"""

from __future__ import annotations

import datetime as dt
import decimal
import re
import statistics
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
    # Free-text line wording ("Payslip fee - Jul 2026"). Optional: gives detail below the service.
    line_column: str = ""
    category_column: str = "RevenueCategory"
    amount_column: str = "NetAmountLocal"
    vat_column: str = "VATAmount"
    rate_column: str = "RateToLocal"
    doc_kind_column: str = "DocKind"
    # DocKind values that are credit notes. Their amounts are made negative if stored positive.
    credit_kinds: list[str] = field(default_factory=lambda: ["Credit Memo", "Credit Note", "CreditMemo", "Credit"])
    max_rows: int = 5000
    top_services: int = 15

    @property
    def enabled(self) -> bool:
        return bool(self.view and self.client_filter)

    def columns(self) -> list[str]:
        cols = [self.invoice_column, self.date_column, self.service_column, self.line_column, self.category_column,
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
    renewal_days: int = 60               # licences and visas expiring within this many days
    max_stopped: int = 3                 # at most this many "stopped" points (largest first)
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


_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_PERIOD = re.compile(
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?[\s/.-]+{_MONTH}\b(?:[\s/.,'-]*\d{{2,4}}\b)?"  # 28 Jul 2026
    rf"|\b{_MONTH}[\s/.,'-]*\d{{2,4}}\b"                                       # Jul 2026
    r"|\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b"                                     # 28/07/2026
    r"|\b\d{4}-\d{2}(?:-\d{2})?\b|\b(?:19|20)\d{2}\b|\bq[1-4]\b"
    rf"|(?<=[-–(,/])\s*{_MONTH}(?=\s*(?:$|[-–),/]))|\b(?:for|in|during|month of|to)\s+{_MONTH}\b|\b{_MONTH}\s*$",
    re.IGNORECASE,
)


def service_label(text: Any, limit: int = 80) -> str:
    """Line wording without its period, so the same service groups across months.

    'Payslip fee - Jul 2026' and 'Payslip fee for August 2026' -> 'Payslip fee'
    """
    raw = " ".join(str(text or "").split())
    t = _PERIOD.sub(" ", raw)
    t = re.sub(r"\(\s*[-–,/]*\s*\)", " ", t)
    t = re.sub(r"(?<![\w-])(?:for the month(?: of)?|the month of|month of|for the|for|in|during|from|to|period)\s*(?=$|[-–,;:)])", " ", t, flags=re.I)
    t = re.sub(r"\s+([,;:)])", r"\1", " ".join(t.split()))
    t = t.strip(" -–,;:./")
    t = re.sub(r"\s+(?:for|in|during|of|from|to|for the month of|period|commencing|starting|dated)$", "", t, flags=re.I).strip(" -–,;:./")
    return _clean(t or raw, limit)


def service_key(label: str) -> str:
    """Grouping key: ignores counts and plurals ('fee of 2 payslips' == 'fee of 1 payslip')."""
    words = re.sub(r"[^a-z]+", " ", re.sub(r"\d+", " ", label.lower())).split()
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words) or label.lower()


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
    by_group: dict[tuple[str, str], float] = {}
    totals = {"fees": 0.0, "disbursements": 0.0, "other": 0.0}
    invoices: dict[str, dict[str, Any]] = {}
    dates: list[dt.date] = []

    for r in rows:
        inv = str(_get(r, cfg.invoice_column, default="") or "").strip()
        day = _date(_get(r, cfg.date_column))
        group = _clean(_get(r, cfg.service_column)) or "(no service name)"
        line = _clean(_get(r, cfg.line_column)) if cfg.line_column else ""
        service = service_label(line) if line else group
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

        by_group[(group, cat)] = by_group.get((group, cat), 0.0) + amount
        s = by_service.setdefault((service_key(service), cat),
                                  {"name": service, "group": group, "invoices": set(), "net": 0.0, "days": []})
        s["net"] += amount
        if inv:
            s["invoices"].add(inv)
        if day and amount > 0:
            s["days"].append(day)

        if inv:
            i = invoices.setdefault(inv, {"services": [], "net_local": 0.0, "vat_local": 0.0})
            # full wording here (with its period): "Consultancy fee: Payslip fee - Jul 2026"
            what = group if not line or line.lower() == group.lower() else f"{group}: {line}"
            if what not in i["services"]:
                i["services"].append(what)
            i["net_local"] += amount
            i["vat_local"] += vat

    service_rows = []
    recurring = []
    for (_, cat), s in by_service.items():
        service = s["name"]
        months = sorted({(d.year, d.month) for d in s["days"]})
        days = sorted(set(s["days"]))
        service_rows.append({
            "Service": service,
            **({"Group": s["group"]} if cfg.line_column else {}),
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
                "documents": len(s["invoices"]),
            })

    service_rows.sort(key=lambda x: -abs(x["NetLocal"]))
    recurring.sort(key=lambda x: -x["net_local"])
    shown = service_rows[: cfg.top_services]
    total = sum(totals.values())

    summary = (f"Total billed {_money(total)} excluding VAT = fees {_money(totals['fees'])} "
               f"+ disbursements {_money(totals['disbursements'])}")
    if abs(totals["other"]) >= 0.01:
        summary += f" + other {_money(totals['other'])}"
    top_fee = max((r for r in service_rows if r["Category"] == "fees"), key=lambda r: r["NetLocal"], default=None)
    if top_fee and totals["fees"] > 0 and top_fee["NetLocal"] > 0:
        summary += (f". Largest fee service: {top_fee['Service']}, {_money(top_fee['NetLocal'])} "
                    f"({top_fee['NetLocal'] / totals['fees']:.0%} of fees)")
    section = {
        "key": "revenue",
        "title": "What we billed, by service",
        "summary": summary + ".",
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
        "recurring": [r for r in recurring if r["category"] == "fees"][:10],
    }
    if cfg.line_column:
        section["groups"] = [
            {"Group": g, "Category": c, "NetLocal": round(n, 2)}
            for (g, c), n in sorted(by_group.items(), key=lambda x: -abs(x[1]))
        ]
    for i in invoices.values():
        i["net_local"] = round(i["net_local"], 2)
        i["vat_local"] = round(i["vat_local"], 2)
    return {"section": section, "invoice_services": invoices, "recurring": recurring,
            "all_services": service_rows}


def fill_share_percentages(ownership: dict[str, Any] | None, structure: dict[str, Any] | None) -> None:
    """Work out a shareholder's % from the shares held when the database has none."""
    held = _num(_get(((structure or {}).get("rows") or [{}])[0], "SharesHeld"))
    for r in (ownership or {}).get("rows") or []:
        if held > 0 and _get(r, "Role") == "Shareholder" and not _num(_get(r, "Percentage")) and _num(_get(r, "Shares")) > 0:
            r["Percentage"] = round(_num(_get(r, "Shares")) / held * 100, 2)


def enrich_debt_rows(debt_section: dict[str, Any] | None, invoice_services: dict[str, dict[str, Any]],
                     doc_columns: tuple[str, ...] = ("DocumentNo", "NavDocumentNo")) -> int:
    """Add a `Service` column to unpaid-invoice rows. Returns how many rows were matched."""
    if not debt_section or not debt_section.get("rows"):
        return 0
    matched = 0
    for row in debt_section["rows"]:
        doc = str(_get(row, *doc_columns, default="") or "").strip()
        info = invoice_services.get(doc)
        if info:
            extra = len(info["services"]) - 3
            row["Service"] = "; ".join(info["services"][:3]) + (f"; +{extra} more" if extra > 0 else "")
        else:
            row["Service"] = ""
        matched += bool(info)
    return matched


# ---------------------------------------------------------------- flags


_TOPICS = {
    "small_old_invoice": "debt", "old_invoice": "debt", "recurring_stopped": "billing",
    "tasks_without_wip": "tasks", "cancellation_vs_open_task": "tasks", "structure_issue": "company structure",
    "no_ubo": "company structure", "licence_renewal": "licences", "visa_expiry": "visas", "stale_quote": "quotes",
}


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
    flags: list[dict[str, str]] = []

    def add(severity: str, code: str, point: str):
        flags.append({"severity": severity, "code": code, "topic": _TOPICS[code], "point": point})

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

    # --- recurring fees that stopped (disbursements follow activity, so they never "stop")
    stopped = 0
    for rec in recurring:
        if rec.get("category") != "fees" or stopped >= cfg.max_stopped:
            continue
        last = _date(rec.get("last_billed"))
        gap = int(rec.get("typical_gap_days") or 0)
        if not last or rec.get("months_billed", 0) < cfg.recurring_min_months or not gap:
            continue
        if gap > cfg.recurring_max_gap_days:
            continue
        silent = (as_at - last).days
        if silent > max(cfg.recurring_stopped_factor * gap, 45):
            stopped += 1
            add("high", "recurring_stopped",
                f"'{rec['service']}' was billed on {rec.get('documents', 0)} invoices until "
                f"{_fmt_day(last)}, and not since ({silent} days). Has the service stopped, "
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

    # --- company structure
    issues: dict[str, int] = {}
    for r in (sections.get("structure_issues") or {}).get("rows") or []:
        name = _clean(_get(r, "Exception"))
        if name:
            issues[name] = issues.get(name, 0) + 1
    for name, n in issues.items():
        add("medium", "structure_issue", f"Company structure: {name}{f' ({n} records)' if n > 1 else ''}.")
    for r in (sections.get("structure") or {}).get("rows") or []:
        ubos = _get(r, "ActiveUBOs")
        if ubos is not None and _num(ubos) == 0 and _num(_get(r, "ActiveShareholders")) > 0:
            add("medium", "no_ubo", "Shareholders are recorded, but no beneficial owner (UBO). "
                                    "Record one, or document why none is needed.")

    # --- licences and visas close to expiry
    for r in (sections.get("licences") or {}).get("rows") or []:
        due, left = _date(_get(r, "NextRenewalDue")), _get(r, "DaysToRenewal")
        if due and left is not None and _num(left) <= cfg.renewal_days:
            state = f"was due {_fmt_day(due)}" if _num(left) < 0 else f"is due {_fmt_day(due)}"
            add("high" if _num(left) < 0 else "medium", "licence_renewal",
                f"Licence {_get(r, 'LicenceNumber', default='')} renewal {state}.")
    visas = [r for r in (sections.get("visas") or {}).get("rows") or []
             if _get(r, "DaysToExpiry") is not None and _num(_get(r, "DaysToExpiry")) <= cfg.renewal_days]
    if visas:
        expired = sum(_num(_get(r, "DaysToExpiry")) < 0 for r in visas)
        soon = len(visas) - expired
        parts = ([f"{expired} already expired"] if expired else []) + (
            [f"{soon} expiring within {cfg.renewal_days} days"] if soon else [])
        add("medium", "visa_expiry", f"Visa / ID documents: {' and '.join(parts)}.")

    # --- old open quotes
    quotes = sections.get("quotations") or {}
    old = [r for r in quotes.get("rows") or []
           if _num(_get(r, "DaysOpen")) > cfg.stale_quote_days or _num(_get(r, "IsStale")) == 1]
    for r in old[:3]:
        add("low", "stale_quote",
            f"Quote {_get(r, 'ChargeHeaderID', default='')} '{_clean(_get(r, 'HeaderDescription'), 60)}' "
            f"({_money(_num(_get(r, 'NetValueLocal')))}) has been open {int(_num(_get(r, 'DaysOpen')))} days.")

    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    flags.sort(key=lambda f: order.get(f["severity"], 9))
    return flags[: cfg.max_flags]


def flags_section(flags: list[dict[str, str]]) -> dict[str, Any]:
    rows = [{"Severity": f["severity"], "Topic": f["topic"], "Point": f["point"]} for f in flags]
    return {
        "key": "flags",
        "title": "Points to raise",
        "status": "ok" if rows else "empty",
        "kpis": {},
        "rows": rows,
        "rows_shown": len(rows),
        "rows_total": len(rows),
    }
