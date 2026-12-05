"""Plain-language formatting of amounts, intervals, statuses and dates."""
from __future__ import annotations

from datetime import datetime, timezone

# Stripe's zero-decimal currencies: amounts are already in whole units.
ZERO_DECIMAL = {"bif", "clp", "djf", "gnf", "jpy", "kmf", "krw", "mga", "pyg", "rwf", "ugx",
                "vnd", "vuv", "xaf", "xof", "xpf"}
# Sent to Stripe with two decimals for backwards compatibility, but shown without them.
SHOWN_WITHOUT_DECIMALS = {"isk"}
# Three-decimal currencies.
THREE_DECIMAL = {"bhd", "jod", "kwd", "omr", "tnd"}

SYMBOLS = {"usd": "$", "eur": "€", "gbp": "£", "jpy": "¥", "krw": "₩", "inr": "₹", "cad": "CA$",
           "aud": "A$", "nzd": "NZ$", "brl": "R$", "mxn": "MX$", "cny": "CN¥", "ils": "₪",
           "php": "₱", "thb": "฿", "vnd": "₫", "try": "₺", "ngn": "₦"}

STATUS_LABELS = {
    "active": "active",
    "trialing": "in a free trial",
    "past_due": "behind on payment (past due)",
    "unpaid": "unpaid",
    "paused": "paused",
    "canceled": "canceled",
    "incomplete": "waiting for a first payment",
    "incomplete_expired": "expired before a first payment",
}


def format_amount(unit_amount: int | None, currency: str | None) -> str:
    """Minor units -> '$10.00', '€9.99', '¥1,000', '₩1,000'. None means tiered pricing."""
    if unit_amount is None:
        return "tiered pricing"
    cur = (currency or "").lower()
    if cur in ZERO_DECIMAL:
        value, decimals = unit_amount, 0
    elif cur in SHOWN_WITHOUT_DECIMALS:
        value, decimals = unit_amount / 100, 0
    elif cur in THREE_DECIMAL:
        value, decimals = unit_amount / 1000, 3
    else:
        value, decimals = unit_amount / 100, 2
    sign = "-" if value < 0 else ""
    number = f"{abs(value):,.{decimals}f}"
    symbol = SYMBOLS.get(cur)
    return f"{sign}{symbol}{number}" if symbol else f"{sign}{number} {cur.upper()}".rstrip()


def format_interval(interval: str | None, interval_count: int | None) -> str:
    """('month', 1) -> 'month'; ('month', 3) -> '3 months'."""
    if not interval:
        return ""
    n = interval_count or 1
    return interval if n == 1 else f"{n} {interval}s"


def format_price(snapshot: dict) -> str:
    """A price snapshot -> '$10.00 / month'."""
    amount = format_amount(snapshot.get("unit_amount"), snapshot.get("currency"))
    per = format_interval(snapshot.get("interval"), snapshot.get("interval_count"))
    return f"{amount} / {per}" if per else amount


def billing_label(interval: str | None, interval_count: int | None) -> str:
    """('month', 1) -> 'monthly'; ('week', 2) -> 'every 2 weeks'."""
    if not interval:
        return "with no interval"
    n = interval_count or 1
    if n == 1:
        return {"day": "daily", "week": "weekly", "month": "monthly", "year": "yearly"}.get(interval, f"every {interval}")
    return f"every {n} {interval}s"


def status_label(status: str | None) -> str:
    return STATUS_LABELS.get(status or "", status or "unknown")


def ts_to_date(ts: int | None) -> str | None:
    """Unix timestamp -> 'YYYY-MM-DD' (UTC)."""
    return datetime.fromtimestamp(ts, timezone.utc).date().isoformat() if ts else None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
