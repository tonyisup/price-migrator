"""Port of ../scripts/tests/test_http.py: drive StripeIO through the real stripe-python request
stack with a fake HTTP client and check what goes on the wire."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest
import stripe

from pricemigrate.core.stripe_io import API_VERSION, StripeIO

SUB = {"id": "sub_1", "object": "subscription", "status": "active",
       "items": {"object": "list", "has_more": False, "data": [
           {"id": "si_1", "object": "subscription_item", "quantity": 3,
            "price": {"id": "price_new", "object": "price"}}]}}
ACCOUNT = {"id": "acct_1", "object": "account", "business_profile": {"name": "Acme"}}


class FakeHTTP(stripe.HTTPClient):
    name = "fake"

    def __init__(self):
        super().__init__()
        self.seen = []

    def request(self, method, url, headers, post_data=None):
        self.seen.append((method, url, {k.lower(): v for k, v in headers.items()}, post_data))
        body = ACCOUNT if urlsplit(url).path == "/v1/account" else SUB
        return json.dumps(body), 200, {"request-id": "req_1"}


@pytest.fixture
def http(monkeypatch):
    fake = FakeHTTP()
    monkeypatch.setattr(stripe, "default_http_client", fake)
    monkeypatch.setattr(stripe, "api_key", None)
    return fake


def form(body):
    return parse_qs(body if isinstance(body, str) else body.decode())


def test_update_wire_format(http):
    io = StripeIO("sk_test_x")
    r = io.set_item_price("sub_1", "si_1", "price_new", "price-migrate:run:sub_1:si_1", quantity=3)
    assert len(http.seen) == 1  # no SDK-level retries
    method, url, h, body = http.seen[-1]
    f = form(body)
    assert method == "post" and urlsplit(url).path == "/v1/subscriptions/sub_1", url
    assert h["idempotency-key"] == "price-migrate:run:sub_1:si_1"
    assert h["stripe-version"] == API_VERSION
    assert h["authorization"] == "Bearer sk_test_x"
    assert f == {"items[0][id]": ["si_1"], "items[0][price]": ["price_new"], "items[0][quantity]": ["3"],
                 "proration_behavior": ["none"]}
    assert isinstance(r, dict) and r["items"]["data"][0]["price"]["id"] == "price_new"
    assert io.all_items(r)[0]["quantity"] == 3
    assert stripe.api_key is None


def test_update_without_quantity_for_metered_items(http):
    StripeIO("sk_test_x").set_item_price("sub_1", "si_1", "price_new", "k", quantity=None)
    assert "items[0][quantity]" not in form(http.seen[-1][3])


def test_reads_carry_key_and_version(http):
    io = StripeIO("rk_live_y")
    io.retrieve_subscription("sub_1")
    acct = io.retrieve_account()
    assert acct["business_profile"]["name"] == "Acme"
    for method, url, h, body in http.seen:
        assert method == "get" and body is None
        assert h["authorization"] == "Bearer rk_live_y" and h["stripe-version"] == API_VERSION
        assert "idempotency-key" not in h
    paths = [(urlsplit(u).path, urlsplit(u).query) for _, u, _, _ in http.seen]
    assert paths == [("/v1/subscriptions/sub_1", ""), ("/v1/account", "")]


def test_list_query(http):
    io = StripeIO("sk_test_x")
    empty = json.dumps({"object": "list", "data": [], "has_more": False})
    http.request = lambda m, u, h, p=None: (http.seen.append((m, u, h, p)), (empty, 200, {}))[1]
    list(io.list_subscriptions("active", price="price_old", expand_customer=True))
    q = parse_qs(urlsplit(http.seen[-1][1]).query)
    assert q == {"status": ["active"], "price": ["price_old"], "expand[0]": ["data.customer"], "limit": ["100"]}


def test_picker_and_probe_queries(http):
    io = StripeIO("rk_test_z")
    empty = json.dumps({"object": "list", "data": [], "has_more": False})
    http.request = lambda m, u, h, p=None: (http.seen.append((m, u, h, p)), (empty, 200, {}))[1]
    list(io.list_recurring_prices(include_archived=True))
    list(io.list_recurring_prices())
    for resource in ("prices", "products", "subscriptions", "customers"):
        io.probe(resource)
    seen = [(urlsplit(u).path, parse_qs(urlsplit(u).query)) for m, u, h, p in http.seen]
    assert all(m == "get" and p is None for m, u, h, p in http.seen)
    assert seen == [
        ("/v1/prices", {"type": ["recurring"], "expand[0]": ["data.product"], "limit": ["100"]}),
        ("/v1/prices", {"type": ["recurring"], "expand[0]": ["data.product"], "active": ["true"], "limit": ["100"]}),
        ("/v1/prices", {"type": ["recurring"], "limit": ["1"]}),
        ("/v1/products", {"limit": ["1"]}),
        ("/v1/subscriptions", {"status": ["all"], "limit": ["1"]}),
        ("/v1/customers", {"limit": ["1"]}),
    ]
