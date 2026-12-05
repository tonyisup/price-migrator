"""Preview (dry run): pre-flight the prices, scan Stripe, classify every subscription.

Read-only: nothing here writes to Stripe.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator

from .formatting import format_price, ts_to_date
from .rules import Abort, Config, classify, check_new_price, incompatibility, price_id, price_snapshot, \
    tax_behavior_warning
from .stripe_io import LIVE_STATUSES, StripeIO


@dataclass
class Preflight:
    new: dict             # snapshot of the new price
    current: list[dict]   # snapshots of the current price(s)
    warnings: list[str] = field(default_factory=list)


@dataclass
class PlanResult:
    preflight: Preflight
    statuses: list[str]
    plan: list[dict]            # subscriptions that will be updated
    review: list[dict]          # subscriptions that will not be touched, and why
    already_on_new: list[dict]  # subscriptions skipped because they are already done
    scanned: int

    @property
    def counts(self) -> dict:
        return {"scanned": self.scanned, "to_update": len(self.plan),
                "already_on_new_price": len(self.already_on_new), "needs_review": len(self.review)}


def preflight(io: StripeIO, new_price_id: str, current_price_ids: Iterable[str]) -> Preflight:
    """Load and check the prices. Raises Abort with a plain-language message."""
    current_ids = sorted(set(current_price_ids))
    if not current_ids:
        raise Abort("Choose at least one price that customers are on now.")
    if new_price_id in current_ids:
        raise Abort("The new price can't also be one of the current prices.")
    new = check_new_price(io.retrieve_price(new_price_id), io.live)
    pre = Preflight(new=new, current=[])
    for pid in current_ids:
        old = price_snapshot(io.retrieve_price(pid))
        pre.current.append(old)
        reason = incompatibility(old, new)
        if reason:
            pre.warnings.append(f"Everyone on {format_price(old)} will be listed for review: {reason.text}")
        tax = tax_behavior_warning(old, new)
        if tax and tax not in pre.warnings:  # once, not once per current price
            pre.warnings.append(tax)
    return pre


def scan(io: StripeIO, current_ids: Iterable[str], expand_customer: bool = True) -> Iterator[dict]:
    """Every subscription in a live status with an item on a current price, de-duplicated."""
    seen: set[str] = set()
    ids = sorted(set(current_ids))
    for status in LIVE_STATUSES:
        for pid in ids:
            for sub in io.list_subscriptions(status=status, price=pid, expand_customer=expand_customer):
                if sub["id"] not in seen:
                    seen.add(sub["id"])
                    yield sub


def customer_fields(sub: dict) -> dict:
    """customer_id/name/email from a subscription whose customer may be expanded."""
    c = sub.get("customer")
    if isinstance(c, dict):
        deleted = bool(c.get("deleted"))
        return {"customer_id": c.get("id"),
                "customer_name": None if deleted else c.get("name"),
                "customer_email": None if deleted else c.get("email")}
    return {"customer_id": c, "customer_name": None, "customer_email": None}


def build_plan(io: StripeIO, new_price_id: str, current_price_ids: Iterable[str],
               statuses: Iterable[str] = ("active",),
               on_progress: Callable[[int], None] | None = None) -> PlanResult:
    statuses = sorted(set(statuses))
    unknown = set(statuses) - set(LIVE_STATUSES)
    if unknown or not statuses:
        raise Abort(f"Unknown subscription status: {', '.join(sorted(unknown)) or '(none chosen)'}")
    pre = preflight(io, new_price_id, current_price_ids)
    new = pre.new
    cfg = Config(new=new, current_ids=frozenset(p["id"] for p in pre.current), statuses=frozenset(statuses))

    result = PlanResult(preflight=pre, statuses=statuses, plan=[], review=[], already_on_new=[], scanned=0)
    for sub in scan(io, cfg.current_ids):
        result.scanned += 1
        decision = classify(sub, io.all_items(sub), cfg)
        who = customer_fields(sub)
        base = {"subscription_id": sub["id"], **who, "status": sub["status"]}
        if decision.kind == "update":
            item = decision.item
            result.plan.append({
                **base,
                "item_id": item["id"],
                "old_price_id": price_id(item),
                "quantity": item.get("quantity"),
                "old_amount": item["price"].get("unit_amount"),
                "new_amount": new["unit_amount"],
                "currency": new["currency"],
                # API 2025-03-31+ keeps the period on the item; older versions on the subscription.
                "next_renewal": ts_to_date(item.get("current_period_end") or sub.get("current_period_end")),
                "cancel_at_period_end": bool(sub.get("cancel_at_period_end")),
            })
        elif decision.kind == "skip":
            result.already_on_new.append(base)
        else:
            r = decision.reason
            result.review.append({**base, "reason_code": r.code, "reason_text": r.text, "detail": r.detail})
        if on_progress:
            on_progress(result.scanned)
    return result
