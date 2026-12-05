"""The price picker (SPEC §4.3): prices grouped by product, and the checks that block a choice
that could charge or re-bill customers, before a migration is even created.

The preview and every write re-check the same things against Stripe (planner, rules); these
checks only stop an impossible choice early, with an explanation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from .formatting import billing_label, format_price
from .rules import incompatibility, price_snapshot, tax_behavior_warning
from .stripe_io import StripeIO

MAX_CURRENT = 20  # more than this in one change is almost certainly a mistake


def price_entry(price: dict) -> dict:
    """A price snapshot plus what the picker shows about its product."""
    snap = price_snapshot(price)
    product = price.get("product")
    deleted = isinstance(product, dict) and bool(product.get("deleted"))
    snap["product_active"] = bool(product.get("active", True)) if isinstance(product, dict) and not deleted else None
    snap["label"] = format_price(snap)
    snap["search"] = " ".join(filter(None, [snap["product_name"], snap["nickname"], snap["label"], snap["id"],
                                            (snap["currency"] or "").upper()])).lower()
    return snap


PICKER_ONLY = ("product_active", "label", "search")


def snapshot(entry: dict) -> dict:
    """A picker entry back to the plain price snapshot stored with a migration."""
    return {k: v for k, v in entry.items() if k not in PICKER_ONLY}


@dataclass
class ProductGroup:
    product: str | None
    name: str
    active: bool | None
    prices: list[dict] = field(default_factory=list)


def load_prices(io: StripeIO) -> list[dict]:
    """Every recurring price in the account, archived ones included, as picker entries."""
    return [price_entry(p) for p in io.list_recurring_prices(include_archived=True)]


def group_by_product(entries: Iterable[dict]) -> list[ProductGroup]:
    """Product groups, active products first, then by name; within a group active prices first,
    then by currency, billing period and amount."""
    groups: dict[str | None, ProductGroup] = {}
    for e in entries:
        g = groups.get(e["product"])
        if g is None:
            g = groups[e["product"]] = ProductGroup(
                e["product"], e["product_name"] or "(product name not available)", e.get("product_active"))
        g.prices.append(e)
    period = {"day": 1, "week": 7, "month": 30, "year": 365}
    for g in groups.values():
        g.prices.sort(key=lambda e: (not e["active"], e["currency"] or "",
                                     period.get(e["interval"], 0) * (e["interval_count"] or 1),
                                     e["unit_amount"] is None, e["unit_amount"] or 0, e["id"]))
    return sorted(groups.values(), key=lambda g: (g.active is False, g.name.lower(), g.product or ""))


def _block_message(o: dict, n: dict) -> str | None:
    """incompatibility() phrased for the choice of prices rather than for one customer."""
    reason = incompatibility(o, n)
    if reason is None:
        return None
    old, new = _name(o), _name(n)
    return {
        "currency": f"{old} is in {str(o['currency']).upper()} but {new} is in {str(n['currency']).upper()}. "
                    "Stripe can't change the currency of a subscription.",
        "interval": f"{old} is billed {billing_label(o['interval'], o['interval_count'])} but {new} is billed "
                    f"{billing_label(n['interval'], n['interval_count'])}. Changing the billing period would make "
                    "Stripe bill every customer immediately.",
        "usage_type": f"{old} and {new} are charged differently (one by metered usage, the other a fixed "
                      "amount), so moving customers would change how they are billed.",
        "free_to_paid": f"{old} is free. Moving customers from a free price to a paid one would make Stripe "
                        "charge them immediately.",
    }.get(reason.code, reason.text)


def _name(snap: dict) -> str:
    return f"{snap['product_name']} — {format_price(snap)}" if snap.get("product_name") else format_price(snap)


@dataclass
class ChoiceCheck:
    current: list[dict]
    new: dict | None
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blockers and self.new is not None and bool(self.current)


def check_choice(current: list[dict], new: dict | None, live: bool) -> ChoiceCheck:
    """Blockers and warnings for moving customers on `current` (snapshots) to `new`."""
    chk = ChoiceCheck(current=current, new=new)
    if not current:
        chk.blockers.append("Choose at least one price that customers are on now.")
    if len(current) > MAX_CURRENT:
        chk.blockers.append(f"Choose at most {MAX_CURRENT} current prices at a time.")
    if new is None:
        chk.blockers.append("Choose the price customers should move to.")
        return chk
    if any(p["id"] == new["id"] for p in current):
        chk.blockers.append("The new price is also ticked as a current price. Untick it there.")
    if not new.get("active"):
        chk.blockers.append(f"{_name(new)} is archived in Stripe. Customers can only move to an active price.")
    if new.get("product_active") is False:
        chk.blockers.append(f"The product of {_name(new)} is archived in Stripe. Unarchive the product first, "
                            "or choose a price of an active product.")
    if new.get("type") != "recurring":
        chk.blockers.append(f"{_name(new)} is a one-time price. Choose a subscription (recurring) price.")
    for snap in [new, *current]:
        if bool(snap.get("livemode")) != live:
            chk.blockers.append(f"{_name(snap)} belongs to the other mode (Practice vs Live) than this account.")
    for old in current:
        if old["id"] == new["id"]:
            continue
        msg = _block_message(old, new)
        if msg:
            chk.blockers.append(msg)
        tax = tax_behavior_warning(old, new)
        if tax and tax not in chk.warnings:
            chk.warnings.append(tax)
    if new.get("unit_amount") is None:
        chk.warnings.append(f"{_name(new)} uses tiered pricing, so what each customer pays depends on their "
                            "quantity. The preview can't show the new amount.")
    return chk


def fetch_choice(io: StripeIO, current_ids: Iterable[str], new_id: str | None) -> ChoiceCheck:
    """Look the chosen prices up in Stripe now (not from the list on the page) and check them."""
    ids = list(dict.fromkeys(current_ids))
    if len(ids) > MAX_CURRENT:
        return ChoiceCheck(current=[], new=None, blockers=[f"Choose at most {MAX_CURRENT} current prices at a time."])
    current = [price_entry(io.retrieve_price(pid)) for pid in ids]
    new = price_entry(io.retrieve_price(new_id)) if new_id else None
    return check_choice(current, new, io.live)
