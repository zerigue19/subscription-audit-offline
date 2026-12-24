#!/usr/bin/env python3
"""Subscription Audit Offline - by Zeraig Amine.

Audit recurring subscriptions and bills on your own computer: normalized
monthly/yearly cost, upcoming renewals, trials about to convert, unused
subscriptions, and a 12-month cash-flow forecast.

No account, no bank connection, no network, no upload. Data lives in a
local SQLite file you choose. Python 3.9+ standard library only.
"""
from __future__ import annotations

import argparse
import calendar
import csv
import html
import io
import json
import sqlite3
import sys
from dataclasses import dataclass, asdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

__version__ = "1.0.0"
AUTHOR = "Zeraig Amine"

CYCLES = ("weekly", "monthly", "quarterly", "semiannual", "yearly", "custom")
STATUSES = ("active", "paused", "cancelled")
# Months per cycle for calendar cycles; weekly/custom use day arithmetic.
CYCLE_MONTHS = {"monthly": 1, "quarterly": 3, "semiannual": 6, "yearly": 12}
MAX_ROWS = 100_000


class AuditError(ValueError):
    """User-facing validation error."""


# ---------------------------------------------------------------- money ----
def parse_money(text: str) -> int:
    """Parse a money string into integer cents. Rejects >2 decimals."""
    if text is None:
        raise AuditError("amount is required")
    cleaned = str(text).strip().replace(",", "")
    if not cleaned:
        raise AuditError("amount is required")
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        raise AuditError(f"invalid amount: {text!r}")
    if value < 0:
        raise AuditError("amount must not be negative")
    if value != value.quantize(Decimal("0.01")):
        raise AuditError("amount must have at most 2 decimal places")
    return int((value * 100).to_integral_value())


def format_money(cents: int, currency: str = "") -> str:
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(int(cents)), 100)
    text = f"{sign}{whole:,}.{frac:02d}"
    return f"{text} {currency}".strip()


def _round_cents(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------- dates ----
def parse_date(text: str, field: str = "date") -> date:
    try:
        return date.fromisoformat(str(text).strip())
    except (ValueError, AttributeError):
        raise AuditError(f"invalid {field} (want YYYY-MM-DD): {text!r}")


def add_months(day: date, months: int) -> date:
    """Add calendar months, clamping the day to the target month's length.

    Jan 31 + 1 month -> Feb 28/29. The anchor day is preserved by callers
    that always add from the original anchor, so Jan 31 -> Feb 28 -> Mar 31.
    """
    total = (day.year * 12 + (day.month - 1)) + months
    year, month0 = divmod(total, 12)
    month = month0 + 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def step_date(anchor: date, cycle: str, cycle_days: int | None, steps: int) -> date:
    """Date `steps` cycles after `anchor` (steps may be 0)."""
    if cycle in CYCLE_MONTHS:
        return add_months(anchor, CYCLE_MONTHS[cycle] * steps)
    if cycle == "weekly":
        return anchor + timedelta(days=7 * steps)
    if cycle == "custom":
        if not cycle_days or cycle_days <= 0:
            raise AuditError("custom cycle needs a positive --cycle-days")
        return anchor + timedelta(days=cycle_days * steps)
    raise AuditError(f"unknown cycle: {cycle!r} (choose from {', '.join(CYCLES)})")


def next_renewal(anchor: date, cycle: str, cycle_days: int | None,
                 reference: date) -> date:
    """First renewal date on or after `reference`, rolling from the anchor."""
    if anchor >= reference:
        return anchor
    # Estimate steps, then walk at most a couple of steps either way.
    if cycle in CYCLE_MONTHS:
        months = (reference.year - anchor.year) * 12 + (reference.month - anchor.month)
        steps = max(0, months // CYCLE_MONTHS[cycle] - 1)
    elif cycle == "weekly":
        steps = max(0, (reference - anchor).days // 7 - 1)
    elif cycle == "custom":
        if not cycle_days or cycle_days <= 0:
            raise AuditError("custom cycle needs a positive --cycle-days")
        steps = max(0, (reference - anchor).days // cycle_days - 1)
    else:
        raise AuditError(f"unknown cycle: {cycle!r}")
    while step_date(anchor, cycle, cycle_days, steps) < reference:
        steps += 1
    return step_date(anchor, cycle, cycle_days, steps)


def occurrences(anchor: date, cycle: str, cycle_days: int | None,
                start: date, end: date) -> list[date]:
    """All renewal dates in [start, end] inclusive."""
    if end < start:
        return []
    first = next_renewal(anchor, cycle, cycle_days, start)
    # Recover the step index of `first` by walking from a safe lower bound.
    if cycle in CYCLE_MONTHS:
        months = (first.year - anchor.year) * 12 + (first.month - anchor.month)
        steps = max(0, months // CYCLE_MONTHS[cycle] - 1)
    elif cycle == "weekly":
        steps = max(0, (first - anchor).days // 7 - 1)
    else:
        steps = max(0, (first - anchor).days // int(cycle_days) - 1)
    while step_date(anchor, cycle, cycle_days, steps) < first:
        steps += 1
    out = []
    while True:
        current = step_date(anchor, cycle, cycle_days, steps)
        if current > end:
            break
        out.append(current)
        steps += 1
        if len(out) > MAX_ROWS:
            raise AuditError("too many occurrences in range")
    return out


# ------------------------------------------------------------ subscription --
@dataclass
class Subscription:
    name: str
    amount_cents: int
    currency: str
    cycle: str
    anchor_date: date          # a known renewal / start date
    category: str = "other"
    cycle_days: int | None = None
    trial_end: date | None = None
    last_used: date | None = None
    status: str = "active"
    auto_renew: bool = True
    notes: str = ""
    id: int | None = None

    def validate(self) -> None:
        if not self.name.strip():
            raise AuditError("name is required")
        if self.amount_cents < 0:
            raise AuditError("amount must not be negative")
        if self.cycle not in CYCLES:
            raise AuditError(f"unknown cycle: {self.cycle!r}")
        if self.cycle == "custom" and (not self.cycle_days or self.cycle_days <= 0):
            raise AuditError("custom cycle needs a positive --cycle-days")
        if self.status not in STATUSES:
            raise AuditError(f"unknown status: {self.status!r}")
        cur = self.currency.strip().upper()
        if not (2 <= len(cur) <= 5 and cur.isalpha()):
            raise AuditError(f"invalid currency code: {self.currency!r}")
        self.currency = cur
        self.name = self.name.strip()
        self.category = (self.category or "other").strip().lower() or "other"

    def monthly_cents(self) -> int:
        """Cost normalized to one month (exact rational arithmetic)."""
        amount = Decimal(self.amount_cents)
        if self.cycle in CYCLE_MONTHS:
            return _round_cents(amount / CYCLE_MONTHS[self.cycle])
        if self.cycle == "weekly":
            return _round_cents(amount * 52 / 12)
        # custom: average month = 365.25/12 days
        return _round_cents(amount * Decimal("365.25") / 12 / int(self.cycle_days))

    def yearly_cents(self) -> int:
        amount = Decimal(self.amount_cents)
        if self.cycle in CYCLE_MONTHS:
            return _round_cents(amount * 12 / CYCLE_MONTHS[self.cycle])
        if self.cycle == "weekly":
            return _round_cents(amount * 52)
        return _round_cents(amount * Decimal("365.25") / int(self.cycle_days))

    def next_due(self, reference: date) -> date:
        return next_renewal(self.anchor_date, self.cycle, self.cycle_days, reference)

    def is_unused(self, reference: date, unused_days: int = 60) -> bool:
        if self.status != "active":
            return False
        if self.last_used is not None:
            return (reference - self.last_used).days >= unused_days
        # Never recorded as used and old enough to judge.
        return (reference - self.anchor_date).days >= unused_days


# ---------------------------------------------------------------- storage ---
SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL,
    cycle TEXT NOT NULL,
    cycle_days INTEGER,
    anchor_date TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'other',
    trial_end TEXT,
    last_used TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    auto_renew INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT '',
    UNIQUE(name, currency)
);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def add(self, sub: Subscription) -> int:
        sub.validate()
        try:
            cur = self.conn.execute(
                """INSERT INTO subscriptions
                   (name, amount_cents, currency, cycle, cycle_days, anchor_date,
                    category, trial_end, last_used, status, auto_renew, notes)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sub.name, sub.amount_cents, sub.currency, sub.cycle, sub.cycle_days,
                 sub.anchor_date.isoformat(), sub.category,
                 sub.trial_end.isoformat() if sub.trial_end else None,
                 sub.last_used.isoformat() if sub.last_used else None,
                 sub.status, 1 if sub.auto_renew else 0, sub.notes))
        except sqlite3.IntegrityError:
            raise AuditError(f"already exists: {sub.name!r} ({sub.currency})")
        self.conn.commit()
        return int(cur.lastrowid)

    def all(self) -> list[Subscription]:
        rows = self.conn.execute(
            "SELECT * FROM subscriptions ORDER BY currency, name").fetchall()
        return [self._from_row(r) for r in rows]

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Subscription:
        return Subscription(
            id=row["id"], name=row["name"], amount_cents=row["amount_cents"],
            currency=row["currency"], cycle=row["cycle"], cycle_days=row["cycle_days"],
            anchor_date=date.fromisoformat(row["anchor_date"]), category=row["category"],
            trial_end=date.fromisoformat(row["trial_end"]) if row["trial_end"] else None,
            last_used=date.fromisoformat(row["last_used"]) if row["last_used"] else None,
            status=row["status"], auto_renew=bool(row["auto_renew"]), notes=row["notes"])

    def set_status(self, name: str, status: str) -> int:
        if status not in STATUSES:
            raise AuditError(f"unknown status: {status!r}")
        cur = self.conn.execute(
            "UPDATE subscriptions SET status=? WHERE name=?", (status, name))
        self.conn.commit()
        if cur.rowcount == 0:
            raise AuditError(f"no subscription named {name!r}")
        return cur.rowcount

    def mark_used(self, name: str, when: date) -> None:
        cur = self.conn.execute(
            "UPDATE subscriptions SET last_used=? WHERE name=?",
            (when.isoformat(), name))
        self.conn.commit()
        if cur.rowcount == 0:
            raise AuditError(f"no subscription named {name!r}")

    def remove(self, name: str) -> None:
        cur = self.conn.execute("DELETE FROM subscriptions WHERE name=?", (name,))
        self.conn.commit()
        if cur.rowcount == 0:
            raise AuditError(f"no subscription named {name!r}")


# ---------------------------------------------------------------- analysis --
def active_subs(subs: list[Subscription]) -> list[Subscription]:
    return [s for s in subs if s.status == "active"]


def totals_by_currency(subs: list[Subscription]) -> dict[str, dict[str, int]]:
    """Monthly/yearly totals per currency. Currencies are never mixed:
    no exchange rate is invented."""
    out: dict[str, dict[str, int]] = {}
    for sub in active_subs(subs):
        bucket = out.setdefault(sub.currency, {"monthly": 0, "yearly": 0, "count": 0})
        bucket["monthly"] += sub.monthly_cents()
        bucket["yearly"] += sub.yearly_cents()
        bucket["count"] += 1
    return out


def totals_by_category(subs: list[Subscription]) -> dict[tuple[str, str], int]:
    out: dict[tuple[str, str], int] = {}
    for sub in active_subs(subs):
        key = (sub.currency, sub.category)
        out[key] = out.get(key, 0) + sub.monthly_cents()
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def due_within(subs: list[Subscription], reference: date, days: int):
    """(due_date, subscription) for active auto-renewing subs due soon."""
    limit = reference + timedelta(days=days)
    items = []
    for sub in active_subs(subs):
        if not sub.auto_renew:
            continue
        due = sub.next_due(reference)
        if due <= limit:
            items.append((due, sub))
    return sorted(items, key=lambda item: (item[0], item[1].name.lower()))


def trials_ending(subs: list[Subscription], reference: date, days: int):
    limit = reference + timedelta(days=days)
    items = [(s.trial_end, s) for s in active_subs(subs)
             if s.trial_end is not None and reference <= s.trial_end <= limit]
    return sorted(items, key=lambda item: item[0])


def forecast(subs: list[Subscription], reference: date, months: int = 12):
    """Cash actually leaving per calendar month: {(currency, 'YYYY-MM'): cents}.

    Unlike the normalized monthly average, this counts real renewal dates,
    so a yearly plan shows up once, in its renewal month.
    """
    if months <= 0 or months > 60:
        raise AuditError("months must be between 1 and 60")
    end = add_months(reference, months) - timedelta(days=1)
    out: dict[tuple[str, str], int] = {}
    for sub in active_subs(subs):
        if not sub.auto_renew:
            continue
        for when in occurrences(sub.anchor_date, sub.cycle, sub.cycle_days,
                                reference, end):
            key = (sub.currency, f"{when.year:04d}-{when.month:02d}")
            out[key] = out.get(key, 0) + sub.amount_cents
    return dict(sorted(out.items(), key=lambda kv: (kv[0][1], kv[0][0])))


def unused_savings(subs: list[Subscription], reference: date,
                   unused_days: int = 60) -> dict[str, int]:
    """Yearly cents you would save by cancelling unused active subs."""
    out: dict[str, int] = {}
    for sub in subs:
        if sub.is_unused(reference, unused_days):
            out[sub.currency] = out.get(sub.currency, 0) + sub.yearly_cents()
    return out


# ------------------------------------------------------------ import/export -
CSV_FIELDS = ["name", "amount", "currency", "cycle", "cycle_days", "anchor_date",
              "category", "trial_end", "last_used", "status", "auto_renew", "notes"]


def sub_from_mapping(row: dict, line: int = 0) -> Subscription:
    def get(key, default=""):
        value = row.get(key, default)
        return default if value is None else str(value).strip()

    where = f"line {line}: " if line else ""
    try:
        cycle_days = get("cycle_days")
        trial = get("trial_end")
        used = get("last_used")
        auto = get("auto_renew", "yes").lower()
        sub = Subscription(
            name=get("name"),
            amount_cents=parse_money(get("amount")),
            currency=get("currency", "USD") or "USD",
            cycle=(get("cycle", "monthly") or "monthly").lower(),
            cycle_days=int(cycle_days) if cycle_days else None,
            anchor_date=parse_date(get("anchor_date"), "anchor_date"),
            category=get("category", "other") or "other",
            trial_end=parse_date(trial, "trial_end") if trial else None,
            last_used=parse_date(used, "last_used") if used else None,
            status=(get("status", "active") or "active").lower(),
            auto_renew=auto not in ("no", "false", "0", "n"),
            notes=get("notes"),
        )
        sub.validate()
        return sub
    except (AuditError, ValueError) as exc:
        raise AuditError(where + str(exc))


def import_csv(store: Store, path: Path) -> int:
    text = path.read_text(encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "name" not in [f.strip() for f in reader.fieldnames]:
        raise AuditError("CSV needs a header row including at least: name,amount,anchor_date")
    subs = []
    for index, raw in enumerate(reader, start=2):
        if raw is None or all(not (v or "").strip() for v in raw.values()):
            continue
        row = {(k or "").strip(): v for k, v in raw.items()}
        subs.append(sub_from_mapping(row, line=index))
        if len(subs) > MAX_ROWS:
            raise AuditError("too many rows")
    # Validate everything before writing anything.
    seen = set()
    for sub in subs:
        key = (sub.name.lower(), sub.currency)
        if key in seen:
            raise AuditError(f"duplicate in file: {sub.name!r} ({sub.currency})")
        seen.add(key)
    added = 0
    try:
        for sub in subs:
            store.add(sub)
            added += 1
    except AuditError:
        store.conn.rollback()
        raise
    return added


def sub_to_mapping(sub: Subscription) -> dict:
    return {
        "name": sub.name,
        "amount": f"{sub.amount_cents / 100:.2f}",
        "currency": sub.currency,
        "cycle": sub.cycle,
        "cycle_days": sub.cycle_days or "",
        "anchor_date": sub.anchor_date.isoformat(),
        "category": sub.category,
        "trial_end": sub.trial_end.isoformat() if sub.trial_end else "",
        "last_used": sub.last_used.isoformat() if sub.last_used else "",
        "status": sub.status,
        "auto_renew": "yes" if sub.auto_renew else "no",
        "notes": sub.notes,
    }


def write_output(path: Path, content: str, force: bool) -> None:
    if path.exists() and not force:
        raise AuditError(f"{path} already exists (use --force to overwrite)")
    path.write_text(content, encoding="utf-8")


def export_csv(subs: list[Subscription]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS)
    writer.writeheader()
    for sub in subs:
        writer.writerow(sub_to_mapping(sub))
    return buffer.getvalue()


def export_json(subs: list[Subscription], reference: date) -> str:
    payload = {
        "generated_by": f"Subscription Audit Offline {__version__} by {AUTHOR}",
        "reference_date": reference.isoformat(),
        "totals_by_currency": {
            cur: {"monthly": format_money(v["monthly"], cur),
                  "yearly": format_money(v["yearly"], cur), "count": v["count"]}
            for cur, v in totals_by_currency(subs).items()},
        "subscriptions": [
            {**sub_to_mapping(s),
             "monthly_equivalent": format_money(s.monthly_cents(), s.currency),
             "yearly_equivalent": format_money(s.yearly_cents(), s.currency),
             "next_renewal": s.next_due(reference).isoformat()}
            for s in subs],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def export_html(subs: list[Subscription], reference: date) -> str:
    rows = []
    for sub in sorted(subs, key=lambda s: -s.monthly_cents()):
        rows.append(
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td>"
            "<td>{}</td><td>{}</td></tr>".format(
                html.escape(sub.name), html.escape(sub.category),
                html.escape(format_money(sub.amount_cents, sub.currency)),
                html.escape(sub.cycle),
                html.escape(format_money(sub.monthly_cents(), sub.currency)),
                html.escape(sub.next_due(reference).isoformat()),
                html.escape(sub.status)))
    totals = "".join(
        f"<li>{html.escape(cur)}: {html.escape(format_money(v['monthly'], cur))}/month, "
        f"{html.escape(format_money(v['yearly'], cur))}/year "
        f"({v['count']} active)</li>"
        for cur, v in totals_by_currency(subs).items())
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Subscription audit - {reference.isoformat()}</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;color:#111}}
table{{border-collapse:collapse}}td,th{{border:1px solid #ccc;padding:.4rem .6rem}}
th{{background:#f0f0f0;text-align:left}}</style></head><body>
<h1>Subscription audit</h1>
<p>Reference date: {reference.isoformat()} &middot; Generated offline by
Subscription Audit Offline {__version__} by {AUTHOR}. No data left this computer.</p>
<h2>Totals (currencies are never mixed)</h2><ul>{totals or '<li>No active subscriptions.</li>'}</ul>
<table><tr><th>Name</th><th>Category</th><th>Amount</th><th>Cycle</th>
<th>Per month</th><th>Next renewal</th><th>Status</th></tr>
{''.join(rows)}</table></body></html>
"""


# ------------------------------------------------------------------ report --
def build_report(subs: list[Subscription], reference: date,
                 due_days: int = 30, unused_days: int = 60) -> str:
    lines = [f"Subscription audit - {reference.isoformat()}",
             f"By {AUTHOR} - offline, nothing was uploaded.", ""]
    totals = totals_by_currency(subs)
    if not totals:
        lines.append("No active subscriptions recorded yet.")
        return "\n".join(lines)
    lines.append("Normalized cost (active only, currencies kept separate):")
    for cur, value in totals.items():
        lines.append(f"  {cur}: {format_money(value['monthly'], cur)}/month, "
                     f"{format_money(value['yearly'], cur)}/year "
                     f"({value['count']} active)")
    lines += ["", "By category (per month):"]
    for (cur, category), cents in totals_by_category(subs).items():
        lines.append(f"  {category:<16} {format_money(cents, cur)}")
    lines += ["", f"Renewals due in the next {due_days} days:"]
    due = due_within(subs, reference, due_days)
    if due:
        for when, sub in due:
            lines.append(f"  {when.isoformat()}  {sub.name:<24} "
                         f"{format_money(sub.amount_cents, sub.currency)} ({sub.cycle})")
    else:
        lines.append("  none")
    trials = trials_ending(subs, reference, due_days)
    if trials:
        lines += ["", f"Free trials ending in the next {due_days} days:"]
        for when, sub in trials:
            lines.append(f"  {when.isoformat()}  {sub.name} converts to "
                         f"{format_money(sub.amount_cents, sub.currency)}/{sub.cycle}")
    unused = [s for s in subs if s.is_unused(reference, unused_days)]
    if unused:
        lines += ["", f"Possibly unused (no use recorded for {unused_days}+ days):"]
        for sub in sorted(unused, key=lambda s: -s.yearly_cents()):
            last = sub.last_used.isoformat() if sub.last_used else "never recorded"
            lines.append(f"  {sub.name:<24} {format_money(sub.yearly_cents(), sub.currency)}/year"
                         f"  last used: {last}")
        for cur, cents in unused_savings(subs, reference, unused_days).items():
            lines.append(f"  Cancelling all of them saves "
                         f"{format_money(cents, cur)}/year.")
    lines += ["", "Cash-flow forecast (real renewal dates, next 12 months):"]
    for (cur, month), cents in forecast(subs, reference, 12).items():
        lines.append(f"  {month}  {format_money(cents, cur)}")
    return "\n".join(lines)


# --------------------------------------------------------------------- CLI --
def _reference(args) -> date:
    return parse_date(args.today, "today") if getattr(args, "today", None) else date.today()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="subscription_audit.py",
        description=f"Subscription Audit Offline {__version__} by {AUTHOR} - "
                    "audit recurring subscriptions locally, no account, no upload.")
    parser.add_argument("--db", default="subscriptions.db",
                        help="local SQLite file (default: subscriptions.db)")
    parser.add_argument("--today", help="reference date YYYY-MM-DD (default: today)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="add a subscription")
    p_add.add_argument("name")
    p_add.add_argument("amount", help="e.g. 9.99")
    p_add.add_argument("--currency", default="USD")
    p_add.add_argument("--cycle", default="monthly", choices=CYCLES)
    p_add.add_argument("--cycle-days", type=int)
    p_add.add_argument("--anchor", required=True,
                       help="a known renewal/start date YYYY-MM-DD")
    p_add.add_argument("--category", default="other")
    p_add.add_argument("--trial-end")
    p_add.add_argument("--last-used")
    p_add.add_argument("--status", default="active", choices=STATUSES)
    p_add.add_argument("--no-auto-renew", action="store_true")
    p_add.add_argument("--notes", default="")

    sub.add_parser("list", help="list subscriptions by monthly cost")

    p_import = sub.add_parser("import", help="import a CSV file (all-or-nothing)")
    p_import.add_argument("csv_file")

    p_report = sub.add_parser("report", help="full audit report")
    p_report.add_argument("--due-days", type=int, default=30)
    p_report.add_argument("--unused-days", type=int, default=60)

    p_due = sub.add_parser("due", help="renewals and trials ending soon")
    p_due.add_argument("--days", type=int, default=30)

    p_fc = sub.add_parser("forecast", help="cash-flow forecast by month")
    p_fc.add_argument("--months", type=int, default=12)

    p_status = sub.add_parser("set-status", help="active / paused / cancelled")
    p_status.add_argument("name")
    p_status.add_argument("status", choices=STATUSES)

    p_used = sub.add_parser("used", help="record that you used it today")
    p_used.add_argument("name")

    p_remove = sub.add_parser("remove", help="delete a subscription")
    p_remove.add_argument("name")

    p_export = sub.add_parser("export", help="export csv / json / html")
    p_export.add_argument("format", choices=("csv", "json", "html"))
    p_export.add_argument("output")
    p_export.add_argument("--force", action="store_true")

    args = parser.parse_args(argv)
    reference = _reference(args)
    store = Store(args.db)
    try:
        if args.command == "add":
            item = Subscription(
                name=args.name, amount_cents=parse_money(args.amount),
                currency=args.currency, cycle=args.cycle, cycle_days=args.cycle_days,
                anchor_date=parse_date(args.anchor, "anchor"), category=args.category,
                trial_end=parse_date(args.trial_end, "trial-end") if args.trial_end else None,
                last_used=parse_date(args.last_used, "last-used") if args.last_used else None,
                status=args.status, auto_renew=not args.no_auto_renew, notes=args.notes)
            store.add(item)
            print(f"Added {item.name}: {format_money(item.amount_cents, item.currency)}"
                  f"/{item.cycle} = {format_money(item.monthly_cents(), item.currency)}/month, "
                  f"next renewal {item.next_due(reference).isoformat()}")
        elif args.command == "list":
            subs = sorted(store.all(), key=lambda s: -s.monthly_cents())
            if not subs:
                print("No subscriptions recorded yet.")
            for item in subs:
                print(f"{item.name:<24} {format_money(item.amount_cents, item.currency):>14}"
                      f"/{item.cycle:<10} {format_money(item.monthly_cents(), item.currency):>14}/mo"
                      f"  next {item.next_due(reference).isoformat()}  [{item.status}]")
        elif args.command == "import":
            count = import_csv(store, Path(args.csv_file))
            print(f"Imported {count} subscription(s).")
        elif args.command == "report":
            print(build_report(store.all(), reference, args.due_days, args.unused_days))
        elif args.command == "due":
            subs = store.all()
            for when, item in due_within(subs, reference, args.days):
                print(f"{when.isoformat()}  renewal  {item.name:<24} "
                      f"{format_money(item.amount_cents, item.currency)}")
            for when, item in trials_ending(subs, reference, args.days):
                print(f"{when.isoformat()}  TRIAL ENDS  {item.name:<24} "
                      f"then {format_money(item.amount_cents, item.currency)}/{item.cycle}")
        elif args.command == "forecast":
            for (cur, month), cents in forecast(store.all(), reference, args.months).items():
                print(f"{month}  {format_money(cents, cur)}")
        elif args.command == "set-status":
            store.set_status(args.name, args.status)
            print(f"{args.name} is now {args.status}.")
        elif args.command == "used":
            store.mark_used(args.name, reference)
            print(f"Recorded use of {args.name} on {reference.isoformat()}.")
        elif args.command == "remove":
            store.remove(args.name)
            print(f"Removed {args.name}.")
        elif args.command == "export":
            subs = store.all()
            content = {"csv": export_csv(subs),
                       "json": export_json(subs, reference),
                       "html": export_html(subs, reference)}[args.format]
            write_output(Path(args.output), content, args.force)
            print(f"Wrote {args.output}")
        return 0
    except AuditError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
