"""The migration rules (SPEC §6), as pure functions over plain dicts.

classify() is used by the preview and again, on freshly fetched data, just before every write,
so both apply exactly the same rules. Anything uncertain is routed to review, never changed.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .formatting import billing_label, status_label


class Abort(Exception):
    """A precondition failed; nothing more should be done. The message is shown to the user."""


@dataclass(frozen=True)
class Reason:
    code: str    # stable identifier, stored in the database
    text: str    # plain-language sentence for the user
    detail: str  # technical detail for the details row and CSV


@dataclass(frozen=True)
class Decision:
    kind: Literal["update", "skip", "review"]
    item: dict | None = None      # the item to change, when kind == "update"
    reason: Reason | None = None  # why, when kind is "skip" or "review"


@dataclass(frozen=True)
class Config:
    new: dict                   # price_snapshot() of the new price
    current_ids: frozenset[str]  # the price(s) customers are on now; at least one
    statuses: frozenset[str]    # statuses chosen for migration (default: active)

    def __post_init__(self):
        if not self.current_ids:
            raise ValueError("At least one current price is required.")
        if self.new["id"] in self.current_ids:
            raise ValueError("The new price can't also be a current price.")


def price_id(item: dict) -> str | None:
    p = item.get("price")
    return p["id"] if isinstance(p, dict) else p


def price_snapshot(price: dict) -> dict:
    """The fields of a price the rules and the pages need. `product` may be expanded."""
    rec = price.get("recurring") or {}
    product = price.get("product")
    product_name = None
    if isinstance(product, dict):
        product_name = None if product.get("deleted") else product.get("name")
        product = product.get("id")
    return {
        "id": price["id"],
        "product": product,
        "product_name": product_name,
        "nickname": price.get("nickname"),
        "currency": price.get("currency"),
        "unit_amount": price.get("unit_amount"),
        "interval": rec.get("interval"),
        "interval_count": rec.get("interval_count"),
        "usage_type": rec.get("usage_type"),
        "tax_behavior": price.get("tax_behavior"),
        "livemode": price.get("livemode"),
        "active": price.get("active"),
        "type": price.get("type"),
    }


def check_new_price(price: dict, live: bool) -> dict:
    """Pre-flight on the new price. Returns its snapshot or raises Abort."""
    snap = price_snapshot(price)
    if not price.get("active"):
        raise Abort("The new price is archived (not active) in Stripe. Pick an active price.")
    if price.get("type") != "recurring":
        raise Abort("The new price is a one-time price. Pick a recurring (subscription) price.")
    if bool(price.get("livemode")) != live:
        raise Abort("The new price belongs to the other mode (Practice vs Live) than this connection.")
    return snap


def incompatibility(o: dict, n: dict) -> Reason | None:
    """Why moving an item from price snapshot `o` to price snapshot `n` could charge or re-bill
    the customer now, or None if it is a pure price swap at the next renewal."""
    if o["currency"] != n["currency"]:
        return Reason("currency",
                      f"This customer pays in {str(o['currency']).upper()}, but the new price is in "
                      f"{str(n['currency']).upper()}.",
                      f"currency differs ({o['currency']} -> {n['currency']})")
    for f in ("interval", "interval_count"):
        if o[f] != n[f]:
            # Stripe resets the billing cycle and invoices immediately, even with proration none.
            return Reason("interval",
                          f"This customer is billed {billing_label(o['interval'], o['interval_count'])}, but the "
                          f"new price is billed {billing_label(n['interval'], n['interval_count'])}. Changing "
                          "that would make Stripe bill them immediately.",
                          f"billing {f} differs ({o[f]} -> {n[f]}); Stripe would invoice immediately")
    if o["usage_type"] != n["usage_type"]:
        return Reason("usage_type",
                      "The current and new prices are charged differently (one by metered usage, the "
                      "other a fixed amount).",
                      f"usage_type differs ({o['usage_type']} -> {n['usage_type']})")
    if o["unit_amount"] == 0 and n["unit_amount"] != 0:
        return Reason("free_to_paid",
                      "This customer is on a free price. Moving them to a paid price would make Stripe "
                      "charge them immediately.",
                      "moves from a free price to a paid one; Stripe would invoice immediately")
    return None


TAX_LABELS = {"exclusive": "tax added on top of the price", "inclusive": "tax included in the price"}


def tax_label(tax_behavior: str | None) -> str:
    return TAX_LABELS.get(tax_behavior or "", "no tax setting")


def tax_behavior_warning(o: dict, n: dict) -> str | None:
    """Snapshots -> a warning if the tax setting (inclusive/exclusive) differs. Not set and
    "unspecified" are the same thing."""
    if tax_label(o["tax_behavior"]) != tax_label(n["tax_behavior"]):
        return (f"The tax setting differs ({tax_label(o['tax_behavior'])} → {tax_label(n['tax_behavior'])}), "
                "so what customers pay may change by more than the price difference.")
    return None


def has_discount(sub: dict, item: dict) -> bool:
    return bool(sub.get("discount") or sub.get("discounts") or item.get("discounts") or item.get("discount"))


def classify(sub: dict, items: list[dict], cfg: Config) -> Decision:
    """The first matching rule wins (SPEC §6, rules 1-13)."""
    new = cfg.new

    # 1
    if sub["status"] not in cfg.statuses:
        return _review("status_not_selected",
                       f"This subscription is {status_label(sub['status'])}, which you didn't choose to move.",
                       f"status is {sub['status']} (not selected)")

    on_new = [i for i in items if price_id(i) == new["id"]]
    matching = [i for i in items if price_id(i) in cfg.current_ids]
    # 2
    if on_new and not matching:
        return Decision("skip", reason=Reason("already_on_new_price", "Already on the new price.",
                                              "already on new price"))
    # 3
    if on_new:
        return _review("both_prices",
                       "This subscription already has the new price and still has the current price.",
                       "has an item on the new price and still has an item on the current price")
    # 4
    if not matching:
        return _review("no_current_item", "This subscription no longer has the current price.",
                       "no item on the current price")
    # 5
    if len(matching) > 1:
        return _review("ambiguous_item",
                       "This subscription has more than one item on the current price(s), so it isn't clear "
                       "which one to change.",
                       "more than one item on the current price(s); ambiguous which to change")
    # 6
    if sub.get("schedule"):
        return _review("schedule",
                       "This subscription has a scheduled change in Stripe, which would undo the new price.",
                       "attached to a subscription schedule (it would overwrite the change)")
    # 7
    if sub.get("pending_update"):
        return _review("pending_update",
                       "This subscription has a change waiting for the customer to pay.",
                       "has a pending update awaiting payment")

    item = matching[0]
    old = price_snapshot(item["price"])
    # 8-11
    reason = incompatibility(old, new)
    if reason:
        return Decision("review", reason=reason)
    # 12
    if old["product"] != new["product"] and has_discount(sub, item):
        return _review("discount_product",
                       "This customer has a discount, and the new price is on a different product, so the "
                       "discount might stop applying.",
                       "has a discount and the new price is on a different product (coupon may stop applying)")
    # 13
    if (sub.get("automatic_tax") or {}).get("enabled") and new["tax_behavior"] in (None, "unspecified"):
        return _review("automatic_tax",
                       "Stripe calculates tax for this customer, but the new price has no tax setting "
                       "(inclusive or exclusive).",
                       "automatic tax is on but the new price has no tax_behavior set")
    return Decision("update", item=item)


def _review(code: str, text: str, detail: str) -> Decision:
    return Decision("review", reason=Reason(code, text, detail))

