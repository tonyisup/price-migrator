"""Verify: re-check every planned subscription against Stripe and sweep for leftovers. Read-only."""
from __future__ import annotations

from typing import Callable, Iterable

import stripe

from .formatting import now_iso
from .planner import customer_fields, scan
from .rules import price_id
from .stripe_io import LIVE_STATUSES, StripeIO, explain_error


def verify(io: StripeIO, new_price_id: str, current_ids: Iterable[str], statuses: Iterable[str],
           rows: Iterable[dict], review_count: int,
           on_progress: Callable[[int], None] | None = None) -> dict:
    """Returns a report: counts, one outcome per planned row, and the sweep results."""
    current_ids, statuses = sorted(set(current_ids)), set(statuses)
    outcomes: list[dict] = []
    counts = {"planned": 0, "migrated": 0, "not_migrated": 0, "ended_since_preview": 0, "errors": 0}

    def record(sid: str, result: str, detail: str | None = None) -> None:
        outcomes.append({"subscription_id": sid, "result": result, "detail": detail})
        counts[result] += 1

    for n, row in enumerate(rows, 1):
        counts["planned"] += 1
        sid = row["subscription_id"]
        try:
            sub = io.retrieve_subscription(sid)
            items = io.all_items(sub)
        except stripe.StripeError as e:
            record(sid, "errors", explain_error(e))
            continue
        finally:
            if on_progress:
                on_progress(n)
        if sub["status"] not in LIVE_STATUSES:
            record(sid, "ended_since_preview", f"Subscription is now {sub['status']}.")
            continue
        item = next((i for i in items if i["id"] == row["item_id"]), None)
        if item is None:
            record(sid, "not_migrated", "The planned item is no longer on the subscription.")
        elif price_id(item) != new_price_id:
            record(sid, "not_migrated", f"Still on price {price_id(item)}.")
        elif row.get("quantity") is not None and item.get("quantity") != row["quantity"]:
            record(sid, "not_migrated", f"Quantity is {item.get('quantity')}, planned {row['quantity']}.")
        else:
            record(sid, "migrated")

    # Sweep: anything in the selected statuses still on a current price (should match review).
    remaining = [{"subscription_id": s["id"], **customer_fields(s), "status": s["status"]}
                 for s in scan(io, current_ids) if s["status"] in statuses]
    on_new = sum(1 for status in LIVE_STATUSES for _ in io.list_subscriptions(status=status, price=new_price_id))

    counts.update(needs_review_from_preview=review_count,
                  still_on_current_price=len(remaining),
                  total_on_new_price=on_new)
    return {"generated_at": now_iso(), "counts": counts, "outcomes": outcomes,
            "still_on_current_price": remaining}
