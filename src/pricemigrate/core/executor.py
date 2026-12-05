"""Run: apply plan rows one at a time, re-checking each subscription against Stripe first."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable

from .rules import Abort, Config, classify, check_new_price, price_id
from .stripe_io import StripeIO, explain_error, is_retryable

RESULTS = ("updated", "skipped", "review", "failed")
# Fields of the new price that must not have changed since the preview.
PINNED_FIELDS = ("currency", "interval", "interval_count", "usage_type", "unit_amount", "product",
                 "tax_behavior")


def new_run_id() -> str:
    """New per run, so a re-run after a fix never gets Stripe's cached response for a key."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]


def idempotency_key(run_id: str, subscription_id: str, item_id: str) -> str:
    return f"price-migrate:{run_id}:{subscription_id}:{item_id}"


def reload_config(io: StripeIO, planned_new: dict, current_ids: Iterable[str],
                  statuses: Iterable[str]) -> Config:
    """Re-check the new price against Stripe before a run. Raises Abort if it changed."""
    new = check_new_price(io.retrieve_price(planned_new["id"]), io.live)
    for f in PINNED_FIELDS:
        if new[f] != planned_new[f]:
            raise Abort(f"The new price was changed in Stripe since the preview ({f}). "
                        "Run the preview again before continuing.")
    return Config(new=new, current_ids=frozenset(current_ids), statuses=frozenset(statuses))


@dataclass
class RunResult:
    run_id: str
    counts: dict = field(default_factory=lambda: dict.fromkeys(RESULTS, 0))
    stopped: bool = False


def execute(io: StripeIO, cfg: Config, rows: Iterable[dict], run_id: str,
            on_event: Callable[[dict], None] | None = None,
            should_stop: Callable[[], bool] | None = None) -> RunResult:
    """Apply each plan row. One failure never stops the run.

    on_event(event) is called once per row, after its Stripe calls returned and before the next
    row starts, so the caller can commit it. should_stop() is checked between rows, never during
    a request."""
    result = RunResult(run_id=run_id)
    new_id = cfg.new["id"]

    for row in rows:
        if should_stop and should_stop():
            result.stopped = True
            break
        sid, iid = row["subscription_id"], row["item_id"]
        event = _apply_one(io, cfg, row, run_id, new_id)
        event.update(subscription_id=sid, item_id=iid)
        result.counts[event["result"]] += 1
        if on_event:
            on_event(event)
    return result


def _apply_one(io: StripeIO, cfg: Config, row: dict, run_id: str, new_id: str) -> dict:
    sid, iid = row["subscription_id"], row["item_id"]
    phase = "check"  # check -> write -> confirm
    try:
        sub = io.retrieve_subscription(sid)
        decision = classify(sub, io.all_items(sub), cfg)
        if decision.kind == "skip":
            return {"result": "skipped", "code": decision.reason.code, "detail": decision.reason.text}
        if decision.kind == "review":
            r = decision.reason
            return {"result": "review", "code": r.code,
                    "detail": f"Changed since the preview: {r.text}", "technical": r.detail}
        item = decision.item
        if item["id"] != iid or price_id(item) != row["old_price_id"]:
            return {"result": "review", "code": "changed_item",
                    "detail": "Changed since the preview: the subscription's items are different now.",
                    "technical": f"item {item['id']} on {price_id(item)}, planned {iid} on {row['old_price_id']}"}

        qty = item.get("quantity")  # as it is in Stripe now; sent so Stripe keeps it
        phase = "write"
        updated = io.set_item_price(sid, iid, new_id, idempotency_key(run_id, sid, iid), quantity=qty)
        phase = "confirm"
        after = next((i for i in io.all_items(updated) if i["id"] == iid), None)
        got = price_id(after) if after else None
        if got != new_id:
            return {"result": "failed", "code": "unexpected_response",
                    "detail": "Stripe accepted the change but the item is not on the new price.",
                    "technical": f"update returned item price {got}"}
        if qty is not None and after.get("quantity") != qty:
            return {"result": "failed", "code": "quantity_changed",
                    "detail": f"Moved, but Stripe now shows quantity {after.get('quantity')} instead of {qty}. "
                              "Set the quantity back in Stripe.",
                    "technical": f"quantity {qty} -> {after.get('quantity')} after the update"}
        return {"result": "updated", "code": None, "detail": None,
                "from": row["old_price_id"], "to": new_id}
    except Exception as e:  # never let one bad record stop the run
        event = {"result": "failed", "code": type(e).__name__, "detail": explain_error(e)}
        # A retryable error on the write may hide a change Stripe applied; an error after it
        # returned means it was applied but couldn't be confirmed.
        if (phase == "write" and is_retryable(e)) or phase == "confirm":
            event["outcome_unknown"] = True
            event["detail"] += " The outcome is unknown; running again is safe."
        return event
