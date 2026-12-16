"""CSV exports (preview, review list, report). Streamed as a browser download and never written
to disk by the app (SPEC §7).

Customer names and emails come from Stripe and can be set by customers themselves, so every
cell that a spreadsheet would read as a formula is neutralised.
"""
from __future__ import annotations

import csv
import io
from datetime import date

from fastapi.responses import Response

from ..core.formatting import format_amount, status_label

FORMULA_START = ("=", "+", "-", "@", "\t", "\r", "\n", "|", "%")
OUTCOME_LABELS = {
    None: "Not moved yet",
    "updated": "Moved",
    "skipped": "Already on the new price",
    "review": "Needs review (changed since the preview)",
    "failed": "Failed",
}
VERIFY_LABELS = {
    "migrated": "On the new price",
    "not_migrated": "Not on the new price",
    "ended_since_preview": "Subscription ended since the preview",
    "errors": "Couldn't check",
}


def safe(value) -> str:
    """A cell value that Excel, Numbers and Google Sheets will show as text, never run."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    text = str(value)
    return "'" + text if text.startswith(FORMULA_START) else text


def dashboard_url(subscription_id: str, live: bool | None) -> str:
    if live is None:
        return ""
    return f"https://dashboard.stripe.com/{'' if live else 'test/'}subscriptions/{subscription_id}"


def csv_response(name: str, migration_id: int, header: list[str], rows: list[list], demo: bool) -> Response:
    buf = io.StringIO()
    buf.write("﻿")  # byte-order mark: Excel then reads the file as UTF-8
    w = csv.writer(buf)
    if demo:
        header[-1] = "Sample data"
        for row in rows:
            row[-1] = "Demo"
    w.writerow(header)
    for row in rows:
        w.writerow([safe(v) for v in row])
    filename = f"price-change-{migration_id}-{name}-{date.today().isoformat()}.csv"
    if demo:
        filename = "demo-" + filename
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def plan_csv(m: dict, rows: list[dict], live: bool | None) -> Response:
    header = ["Customer name", "Email", "Status", "Current price", "New price", "Quantity", "Next renewal",
              "Cancels at period end", "Result", "Result detail", "Customer ID", "Subscription ID",
              "Subscription item ID", "Current price ID", "New price ID", "Show in Stripe"]
    out = [[r["customer_name"], r["customer_email"], status_label(r["status"]),
            format_amount(r["old_amount"], r["currency"]), format_amount(r["new_amount"], r["currency"]),
            r["quantity"], r["next_renewal"], r["cancel_at_period_end"], OUTCOME_LABELS.get(r["outcome"], r["outcome"]),
            r["outcome_detail"], r["customer_id"], r["subscription_id"], r["item_id"], r["old_price_id"],
            m["new_price"]["id"], dashboard_url(r["subscription_id"], live)] for r in rows]
    return csv_response("customers-to-move", m["id"], header, out, live is None)


def review_csv(m: dict, rows: list[dict], live: bool | None) -> Response:
    header = ["Customer name", "Email", "Status", "Why it needs review", "Technical detail", "Reason code",
              "Customer ID", "Subscription ID", "Show in Stripe"]
    out = [[r["customer_name"], r["customer_email"], status_label(r["status"]), r["reason_text"], r["detail"],
            r["reason_code"], r["customer_id"], r["subscription_id"], dashboard_url(r["subscription_id"], live)]
           for r in rows]
    return csv_response("needs-review", m["id"], header, out, live is None)


def report_csv(m: dict, report: dict, plan: list[dict], live: bool | None) -> Response:
    by_sid = {r["subscription_id"]: r for r in plan}
    header = ["Customer name", "Email", "Checked result", "Checked detail", "Run result", "Run detail",
              "Customer ID", "Subscription ID", "Show in Stripe"]
    out = []
    for o in report.get("outcomes", []):
        r = by_sid.get(o["subscription_id"], {})
        out.append([r.get("customer_name"), r.get("customer_email"), VERIFY_LABELS.get(o["result"], o["result"]),
                    o.get("detail"), OUTCOME_LABELS.get(r.get("outcome"), r.get("outcome")), r.get("outcome_detail"),
                    r.get("customer_id"), o["subscription_id"], dashboard_url(o["subscription_id"], live)])
    for s in report.get("still_on_current_price", []):
        out.append([s.get("customer_name"), s.get("customer_email"), "Still on the current price",
                    f"Status: {status_label(s.get('status'))}", "", "", s.get("customer_id"), s["subscription_id"],
                    dashboard_url(s["subscription_id"], live)])
    return csv_response("report", m["id"], header, out, live is None)
