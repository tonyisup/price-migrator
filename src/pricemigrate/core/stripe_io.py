"""Retrying, paginating access to the Stripe API for one connection.

Every call passes the connection's key and the pinned API version as request options. The
`stripe.api_key` global is never set, because two saved connections can hold different keys.
"""
from __future__ import annotations

import random
import re
import time
from typing import Any, Callable, Iterator

import stripe

API_VERSION = "2026-11-18.endive"  # the version the reference script was tested against
LIVE_STATUSES = ("active", "trialing", "past_due", "unpaid", "paused")
MAX_RETRIES = 6
RETRYABLE = (stripe.RateLimitError, stripe.APIConnectionError, stripe.APIError)

sleep = time.sleep  # tests replace this


def plain(obj: Any) -> Any:
    """Stripe objects -> plain dicts (stripe-python 13+ objects are no longer dicts)."""
    if isinstance(obj, dict) and not isinstance(obj, stripe.StripeObject):
        return obj
    return obj.to_dict(recursive=True)


def is_retryable(e: BaseException) -> bool:
    """Rate limits, network errors and 5xx. An APIError with a status below 500 is not."""
    if not isinstance(e, RETRYABLE):
        return False
    status = getattr(e, "http_status", None)
    return not (isinstance(e, stripe.APIError) and status is not None and status < 500)


def with_retry(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call Stripe, backing off on retryable errors: up to MAX_RETRIES attempts,
    min(2^n, 30)s plus 0-1s of jitter between them.

    Safe for writes because every write carries an idempotency key, which a retry reuses."""
    for attempt in range(MAX_RETRIES):
        try:
            return fn(*args, **kwargs)
        except RETRYABLE as e:
            if not is_retryable(e) or attempt == MAX_RETRIES - 1:
                raise
            sleep(min(2**attempt, 30) + random.uniform(0, 1))


def key_mode(api_key: str) -> str | None:
    """'live', 'test', or None if this doesn't look like a secret or restricted key."""
    key = (api_key or "").strip()
    if key.startswith(("sk_live_", "rk_live_")):
        return "live"
    if key.startswith(("sk_test_", "rk_test_")):
        return "test"
    return None


_KEY_RE = re.compile(r"\b(sk|rk|pk)_(live|test)_[A-Za-z0-9*]+")


def redact(text: str) -> str:
    """Mask anything that looks like a Stripe key, for error messages and logs."""
    return _KEY_RE.sub(lambda m: f"{m.group(1)}_{m.group(2)}_…", text)


def explain_error(e: BaseException) -> str:
    """A plain-language sentence for a Stripe error, safe to show and store."""
    msg = redact(getattr(e, "user_message", None) or str(e) or type(e).__name__)
    if isinstance(e, stripe.AuthenticationError):
        return "Stripe did not accept this key. It may have been deleted, expired or mistyped."
    if isinstance(e, stripe.PermissionError):
        return f"This key is missing a permission needed for this step. Stripe said: {msg}"
    if isinstance(e, stripe.RateLimitError):
        return "Stripe is busy (too many requests) and kept asking us to slow down. Try again in a minute."
    if isinstance(e, stripe.APIConnectionError):
        return "Could not reach Stripe. Check the internet connection and try again."
    if isinstance(e, stripe.InvalidRequestError):
        return f"Stripe refused the request: {msg}"
    if isinstance(e, stripe.APIError):
        return f"Stripe had a temporary problem: {msg}"
    if isinstance(e, stripe.StripeError):
        return f"Stripe error: {msg}"
    return redact(f"{type(e).__name__}: {e}")


class StripeIO:
    """All Stripe calls the app makes, for one API key."""

    def __init__(self, api_key: str):
        mode = key_mode(api_key)
        if mode is None:
            raise ValueError("Not a Stripe secret or restricted key (sk_… or rk_…).")
        self.live = mode == "live"
        self._opts = {"api_key": api_key.strip(), "stripe_version": API_VERSION,
                      # with_retry is the only retry layer, so retries keep a predictable count.
                      "max_network_retries": 0}

    def __repr__(self) -> str:  # never show the key
        return f"StripeIO({'live' if self.live else 'test'})"

    def call(self, fn: Callable[..., Any], *args: Any, **params: Any) -> Any:
        return plain(with_retry(fn, *args, **params, **self._opts))

    def iter_list(self, list_fn: Callable[..., Any], **params: Any) -> Iterator[dict]:
        """Paginate a list endpoint with starting_after, retrying each page."""
        params = dict(params, limit=100)
        while True:
            page = self.call(list_fn, **params)
            data = page.get("data") or []
            yield from data
            if not page.get("has_more") or not data:
                return
            params["starting_after"] = data[-1]["id"]

    # ---- reads

    def retrieve_account(self) -> dict:
        return self.call(stripe.Account.retrieve)

    def retrieve_price(self, price_id: str) -> dict:
        return self.call(stripe.Price.retrieve, price_id, expand=["product"])

    def list_recurring_prices(self, include_archived: bool = False) -> Iterator[dict]:
        """Recurring prices with their product. Archived ones are needed as *current* prices:
        customers often stay on a price after it is archived."""
        params: dict[str, Any] = {"type": "recurring", "expand": ["data.product"]}
        if not include_archived:
            params["active"] = True
        return self.iter_list(stripe.Price.list, **params)

    PROBES = {  # resource -> (SDK class name, list params); looked up per call
        "prices": ("Price", {"type": "recurring"}),
        "products": ("Product", {}),
        "subscriptions": ("Subscription", {"status": "all"}),
        "customers": ("Customer", {}),
    }

    def probe(self, resource: str) -> list[dict]:
        """One cheap read (a list of at most one) to check that the key can read `resource`."""
        cls, params = self.PROBES[resource]
        return self.call(getattr(stripe, cls).list, limit=1, **params).get("data") or []

    def list_subscriptions(self, status: str, price: str | None = None,
                           expand_customer: bool = False) -> Iterator[dict]:
        params: dict[str, Any] = {"status": status}
        if price:
            params["price"] = price
        if expand_customer:
            params["expand"] = ["data.customer"]
        return self.iter_list(stripe.Subscription.list, **params)

    def retrieve_subscription(self, subscription_id: str) -> dict:
        return self.call(stripe.Subscription.retrieve, subscription_id)

    def all_items(self, sub: dict) -> list[dict]:
        """Every item of a subscription, fetching the rest if the embedded list is truncated."""
        items = sub["items"]
        if items.get("has_more"):
            return list(self.iter_list(stripe.SubscriptionItem.list, subscription=sub["id"]))
        return items["data"]

    # ---- the one write

    def set_item_price(self, subscription_id: str, item_id: str, new_price_id: str,
                       idempotency_key: str, quantity: int | None = None) -> dict:
        """Swap one item's price with no proration: nothing is charged now. Discounts and
        tax rates are left as they are.

        `quantity` must be the item's current quantity (None for metered items, which have
        none): Stripe resets the quantity to 1 when the price changes without one, which would
        silently cut what multi-seat customers pay (found in the sandbox acceptance run)."""
        item = {"id": item_id, "price": new_price_id}
        if quantity is not None:
            item["quantity"] = quantity
        return self.call(
            stripe.Subscription.modify,
            subscription_id,
            items=[item],
            proration_behavior="none",
            idempotency_key=idempotency_key,
        )
