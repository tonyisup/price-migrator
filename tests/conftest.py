"""An in-memory fake Stripe, installed over the SDK's resource methods (the same approach as
../scripts/tests/test_bulk.py), so the core runs its real retry and pagination code."""
from __future__ import annotations

import copy

import keyring
import keyring.backend
import pytest
import stripe

from pricemigrate.core import stripe_io
from pricemigrate.core.stripe_io import API_VERSION, StripeIO

KEY = "sk_test_x"


def price(pid, amount=1000, interval="month", count=1, currency="usd", product="prod_A", usage="licensed",
          tax_behavior="exclusive", livemode=False, active=True, type="recurring"):
    return {"id": pid, "object": "price", "active": active, "type": type, "livemode": livemode,
            "currency": currency, "unit_amount": amount, "product": product, "tax_behavior": tax_behavior,
            "recurring": {"interval": interval, "interval_count": count, "usage_type": usage}}


class FakeStripe:
    def __init__(self):
        self.prices = {p["id"]: p for p in [
            price("price_old"), price("price_new", 1500), price("price_old_year", 10000, interval="year"),
            price("price_free", 0), price("price_addon", 500, product="prod_B"),
            price("price_new_otherprod", 1500, product="prod_Z"),
            price("price_new_notax", 1500, tax_behavior="unspecified"),
            price("price_metered", 1000, usage="metered"), price("price_eur", 1000, currency="eur"),
            price("price_old_archived", 900, active=False), price("price_onetime", 5000, type="one_time"),
            price("price_gone_product", 2000, product="prod_X"),
        ]}
        self.products = {
            "prod_A": {"id": "prod_A", "object": "product", "name": "Pro plan", "active": True},
            "prod_B": {"id": "prod_B", "object": "product", "name": "Add-on", "active": True},
            "prod_Z": {"id": "prod_Z", "object": "product", "name": "Other plan", "active": True},
            "prod_X": {"id": "prod_X", "object": "product", "name": "Old plan", "active": False},
        }
        self.account = {"id": "acct_1", "object": "account", "business_profile": {"name": "Acme Ltd"},
                        "settings": {"dashboard": {"display_name": "Acme"}}}
        self.denied: set[str] = set()  # resources the key can't read: prices, products, customers, ...
        self.bad_key = False           # every call fails with 401
        self.names: dict[str, str] = {}  # customer id -> name, when a test needs a particular one
        self.subs: dict[str, dict] = {}
        self.fail: dict[str, str] = {}
        self.calls = {"list": 0, "item_list": 0, "retrieve": 0, "modify": []}
        self.opts: list[dict] = []
        self.hook = None  # hook(endpoint, *args) runs before each fake call; tests use it to pause or crash

    # ---- fixtures

    def sub(self, sid, *item_prices, status="active", items_has_more=False, **kw):
        items = [{"id": f"si_{sid}_{n}", "object": "subscription_item",
                  "price": copy.deepcopy(self.prices[p]), "quantity": 2, "current_period_end": 1767225600}
                 for n, p in enumerate(item_prices)]
        self.subs[sid] = dict({
            "id": sid, "object": "subscription", "customer": "cus_" + sid, "status": status,
            "schedule": None, "pending_update": None, "discounts": [], "cancel_at_period_end": False,
            "automatic_tax": {"enabled": False},
            "items": {"object": "list", "data": items[:1] if items_has_more else items,
                      "has_more": items_has_more, "_all": items}}, **kw)
        return self.subs[sid]

    def set_item_price(self, sid, n, pid):
        s = self.subs[sid]
        s["items"]["_all"][n]["price"] = copy.deepcopy(self.prices[pid])
        if not s["items"]["has_more"]:
            s["items"]["data"] = s["items"]["_all"]

    # ---- helpers

    @staticmethod
    def _strip(d):
        d = copy.deepcopy(d)
        if "items" in d:
            d["items"].pop("_all", None)
        return d

    def _obj(self, d):
        return stripe.StripeObject.construct_from(self._strip(d), KEY)

    def _record(self, opts, endpoint=None, *args, resource=None):
        if self.hook and endpoint:
            self.hook(endpoint, *args)
        self.opts.append({k: opts.get(k) for k in ("api_key", "stripe_version", "max_network_retries")})
        if self.bad_key:
            raise stripe.AuthenticationError("Invalid API Key provided: rk_test_****", http_status=401)
        if resource in self.denied:
            raise stripe.PermissionError(f"The provided key does not have the required permissions for {resource}.",
                                         http_status=403)

    def _expand_product(self, p):
        p = copy.deepcopy(p)
        if p["product"] in self.products:
            p["product"] = copy.deepcopy(self.products[p["product"]])
        return p

    # ---- fake endpoints

    def price_retrieve(self, pid, expand=None, **opts):
        self._record(opts, "price", pid, resource="prices")
        if pid not in self.prices:
            raise stripe.InvalidRequestError(f"No such price: '{pid}'", param="price", http_status=404)
        p = self.prices[pid]
        return self._obj(self._expand_product(p) if expand and "product" in expand else p)

    def price_list(self, active=None, type=None, limit=10, starting_after=None, expand=None, **opts):
        self._record(opts, resource="prices")
        if expand:
            self._record({**opts}, resource="products")
        rows = sorted((p for p in self.prices.values()
                       if (active is None or p["active"] == active) and (type is None or p["type"] == type)),
                      key=lambda p: p["id"])
        if starting_after:
            rows = [p for p in rows if p["id"] > starting_after]
        page = [self._expand_product(p) if expand and "data.product" in expand else copy.deepcopy(p)
                for p in rows[:limit]]
        return stripe.ListObject.construct_from({"object": "list", "data": page, "has_more": len(rows) > limit}, KEY)

    def _simple_list(self, resource, data, limit):
        return stripe.ListObject.construct_from({"object": "list", "data": data[:limit],
                                                 "has_more": len(data) > limit}, KEY)

    def product_list(self, limit=10, **opts):
        self._record(opts, resource="products")
        return self._simple_list("products", list(self.products.values()), limit)

    def customer_list(self, limit=10, **opts):
        self._record(opts, resource="customers")
        return self._simple_list("customers", [{"id": "cus_1", "object": "customer", "livemode": False}], limit)

    def account_retrieve(self, **opts):
        self._record(opts, resource="account")
        return self._obj(self.account)

    def sub_list(self, status=None, price=None, limit=10, starting_after=None, expand=None, **opts):
        self._record(opts, "list", status, price, resource="subscriptions")
        self.calls["list"] += 1
        rows = [s for s in self.subs.values() if status in (None, "all", s["status"]) and
                (price is None or any(i["price"]["id"] == price for i in s["items"]["_all"]))]
        rows.sort(key=lambda s: s["id"])
        if starting_after:
            rows = [s for s in rows if s["id"] > starting_after]
        page = [self._strip(s) for s in rows[:limit]]
        if expand and "data.customer" in expand:
            for s in page:
                cid = s["customer"]
                s["customer"] = {"id": cid, "object": "customer", "name": self.names.get(cid, f"Name {cid}"),
                                 "email": f"{cid}@example.com"}
        return stripe.ListObject.construct_from({"object": "list", "data": page,
                                                 "has_more": len(rows) > limit}, KEY)

    def sub_retrieve(self, sid, **opts):
        self._record(opts, "retrieve", sid, resource="subscriptions")
        self.calls["retrieve"] += 1
        return self._obj(self.subs[sid])

    def item_list(self, subscription, limit=10, starting_after=None, **opts):
        self._record(opts)
        self.calls["item_list"] += 1
        items = self.subs[subscription]["items"]["_all"]
        return stripe.ListObject.construct_from({"object": "list", "data": copy.deepcopy(items),
                                                 "has_more": False}, KEY)

    def sub_modify(self, sid, items, proration_behavior, idempotency_key, **opts):
        self._record(opts, "modify", sid)
        self.calls["modify"].append((sid, idempotency_key, proration_behavior, copy.deepcopy(items)))
        f = self.fail.get(sid)
        if f == "ratelimit_once":
            self.fail.pop(sid)
            raise stripe.RateLimitError("slow down")
        if f == "invalid":
            raise stripe.InvalidRequestError("nope", param="items")
        if f == "boom":
            raise ValueError("unexpected shape")
        if f == "connection":
            raise stripe.APIConnectionError("network down")
        if f == "api_error_400":
            raise stripe.APIError("bad", http_status=400)
        s = self.subs[sid]
        for upd in items:
            for i in s["items"]["_all"]:
                if i["id"] == upd["id"]:
                    i["price"] = copy.deepcopy(self.prices[upd["price"]])
                    # Like Stripe: a new price without a quantity resets the quantity to 1.
                    if "quantity" in upd:
                        i["quantity"] = upd["quantity"]
                    elif i.get("quantity") is not None:
                        i["quantity"] = 1
                    if f == "quantity_reset":  # Stripe misbehaving: the quantity changes anyway
                        i["quantity"] = 1
        if self.hook:
            self.hook("modified", sid)
        s["items"]["data"] = (s["items"]["_all"][:len(s["items"]["data"])] if s["items"]["has_more"]
                              else s["items"]["_all"])
        return self._obj(s)

    def modified_ids(self, since=0):
        return [c[0] for c in self.calls["modify"][since:]]


@pytest.fixture
def fake(monkeypatch):
    f = FakeStripe()
    monkeypatch.setattr(stripe.Price, "retrieve", staticmethod(f.price_retrieve))
    monkeypatch.setattr(stripe.Price, "list", staticmethod(f.price_list))
    monkeypatch.setattr(stripe.Product, "list", staticmethod(f.product_list))
    monkeypatch.setattr(stripe.Customer, "list", staticmethod(f.customer_list))
    monkeypatch.setattr(stripe.Account, "retrieve", staticmethod(f.account_retrieve))
    monkeypatch.setattr(stripe.Subscription, "list", staticmethod(f.sub_list))
    monkeypatch.setattr(stripe.Subscription, "retrieve", staticmethod(f.sub_retrieve))
    monkeypatch.setattr(stripe.Subscription, "modify", staticmethod(f.sub_modify))
    monkeypatch.setattr(stripe.SubscriptionItem, "list", staticmethod(f.item_list))
    monkeypatch.setattr(stripe_io, "sleep", lambda s: None)
    monkeypatch.setattr(stripe, "api_key", None)
    yield f
    # The key travels with every request, never through the global.
    assert stripe.api_key is None
    assert all(o["api_key"] and o["stripe_version"] == API_VERSION and o["max_network_retries"] == 0
               for o in f.opts), f.opts[:3]


@pytest.fixture
def io():
    return StripeIO(KEY)


class _NoNetwork(stripe.HTTPClient):
    name = "no-network"

    def request(self, method, url, headers, post_data=None):
        raise AssertionError(f"A test tried to reach Stripe for real: {method.upper()} {url}")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """No test may reach the real Stripe API, whatever key it holds."""
    monkeypatch.setattr(stripe, "default_http_client", _NoNetwork())


class MemoryKeyring(keyring.backend.KeyringBackend):
    priority = 1
    fail = False

    def __init__(self):
        super().__init__()
        self.items: dict[tuple[str, str], str] = {}

    def set_password(self, service, username, password):
        if self.fail:
            raise keyring.errors.KeyringLocked("locked")
        self.items[(service, username)] = password

    def get_password(self, service, username):
        return self.items.get((service, username))

    def delete_password(self, service, username):
        if self.items.pop((service, username), None) is None:
            raise keyring.errors.PasswordDeleteError("not found")


@pytest.fixture
def memory_keyring(monkeypatch):
    """An in-memory Keychain, so tests never touch the real macOS Keychain."""
    from pricemigrate import secrets
    previous = keyring.get_keyring()
    kr = MemoryKeyring()
    monkeypatch.setattr(secrets, "_backend", lambda: kr)
    keyring.set_keyring(kr)
    yield kr
    keyring.set_keyring(previous)
