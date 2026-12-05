"""Fill a Stripe *sandbox* for the acceptance run (SPEC §11, test 6). Never use a live key.

    uv run python sandbox/seed.py --key-file F seed [--plain N]  create the scenario (refuses if one exists)
    uv run python sandbox/seed.py --key-file F snapshot S  record each seed subscription's latest invoice
    uv run python sandbox/seed.py --key-file F check S     after the run: did the migration create invoices?
    uv run python sandbox/seed.py --key-file F status      the seed subscriptions and their prices now
    uv run python sandbox/seed.py --key-file F cleanup     delete seed customers/clocks, archive prices

The key is read from a file (never an argument, never printed). Everything created carries
metadata pm_seed=<tag>, so cleanup only touches what this script made.

The scenario, for the migration "Pro plan $10/$12 per month -> Pro plan 2027 $15 per month":
  250 plain subscriptions by default (moved; --plain N for a bigger account), cancel-at-period-end, multi-item (only the Pro item moves),
  and one subscription per review rule: trialing, past_due (test clock), paused (test clock),
  both prices, two current prices (ambiguous), schedule, pending update, discount + different
  product, automatic tax + new price without tax setting. Plus a canceled one and one already on the
  new price (neither is scanned), and EUR / yearly / free / metered prices for the picker's blocks.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import stripe

API_VERSION = "2026-11-18.endive"
PLAIN = 250  # default number of plain subscriptions; seed --plain N changes it
OPTS: dict = {}


def call(fn, *args, **params):
    """One Stripe call with the key and version as request options, retrying rate limits."""
    for attempt in range(8):
        try:
            return fn(*args, **params, **OPTS)
        except stripe.RateLimitError:
            time.sleep(min(2 ** attempt, 20))
    raise RuntimeError("Stripe kept rate limiting")


def load_key(path: str) -> None:
    key = Path(path).read_text().strip()
    if not key.startswith(("sk_test_", "rk_test_")):
        sys.exit("Refusing: this script only runs with a sandbox (test) key.")
    OPTS.update(api_key=key, stripe_version=API_VERSION, max_network_retries=2)


def get(obj, key):
    """obj[key] or None: Stripe objects aren't dicts (stripe-python 13+)."""
    try:
        return obj[key]
    except (KeyError, TypeError):
        return None


def seed_tag(obj) -> str | None:
    return get(get(obj, "metadata"), "pm_seed")


def seed_objects(objects):
    for obj in objects:
        if seed_tag(obj):
            yield obj


def all_of(list_fn, **params):
    params.setdefault("limit", 100)
    while True:
        page = call(list_fn, **params)
        yield from page.data
        if not page.has_more or not page.data:
            return
        params["starting_after"] = page.data[-1].id


# ---------------------------------------------------------------------------- seed

class Seeder:
    def __init__(self, tag: str):
        self.tag = tag
        self.meta = {"pm_seed": tag}
        self.made: dict[str, list[str]] = {}
        self.skipped: dict[str, str] = {}

    def note(self, scenario: str, sub_id: str) -> None:
        self.made.setdefault(scenario, []).append(sub_id)

    # -- catalog

    def catalog(self) -> None:
        P = lambda **kw: call(stripe.Price.create, metadata=self.meta, **kw)
        self.pro = call(stripe.Product.create, name="Pro plan", metadata=self.meta).id
        self.pro27 = call(stripe.Product.create, name="Pro plan 2027", metadata=self.meta).id
        self.addon_product = call(stripe.Product.create, name="Extra seats add-on", metadata=self.meta).id
        monthly = {"interval": "month"}
        self.cur_a = P(product=self.pro, currency="usd", unit_amount=1000, recurring=monthly,
                       tax_behavior="exclusive", nickname="Pro monthly").id
        self.cur_b = P(product=self.pro, currency="usd", unit_amount=1200, recurring=monthly,
                       tax_behavior="exclusive", nickname="Pro monthly (legacy)").id
        # The new price has no tax setting on purpose: rule 13 (automatic tax) and the picker warning.
        self.new = P(product=self.pro27, currency="usd", unit_amount=1500, recurring=monthly, nickname="Pro 2027").id
        self.addon = P(product=self.addon_product, currency="usd", unit_amount=500, recurring=monthly,
                       tax_behavior="exclusive").id
        # For the picker's blocking checks (never selected for a real move).
        P(product=self.pro, currency="usd", unit_amount=10000, recurring={"interval": "year"},
          tax_behavior="exclusive", nickname="Pro yearly")
        P(product=self.pro, currency="eur", unit_amount=1000, recurring=monthly, tax_behavior="exclusive",
          nickname="Pro monthly (EUR)")
        P(product=self.pro, currency="usd", unit_amount=0, recurring=monthly, nickname="Pro free tier")
        try:
            meter = call(stripe.billing.Meter.create, display_name="PM seed API calls",
                         event_name=f"pm_seed_{self.tag.replace('-', '_')}",
                         default_aggregation={"formula": "sum"})
            P(product=self.pro, currency="usd", unit_amount=1, nickname="Pro usage",
              recurring={"interval": "month", "usage_type": "metered", "meter": meter.id})
        except stripe.StripeError as e:
            self.skipped["metered price"] = str(e.user_message or e)
        self.coupon = call(stripe.Coupon.create, percent_off=20, duration="forever", name="Friends 20%",
                           metadata=self.meta).id

    # -- customers and subscriptions

    def customer(self, n: int, name: str | None, card: bool = True, **kw) -> str:
        params = dict(email=f"pm-seed-{self.tag}-{n:04}@example.com", metadata=self.meta, **kw)
        if name:
            params["name"] = name
        if card:
            params.update(payment_method="pm_card_visa", invoice_settings={"default_payment_method": "pm_card_visa"})
        return call(stripe.Customer.create, **params).id

    def sub(self, scenario: str, customer: str, items: list[dict], **kw) -> str:
        s = call(stripe.Subscription.create, customer=customer, items=items, metadata=self.meta, **kw)
        self.note(scenario, s.id)
        return s.id

    def plain(self, count: int) -> None:
        first = ["Ava", "Ben", "Chloe", "Dan", "Ella", "Finn", "Grace", "Hugo", "Isla", "Jack", "Kara", "Leo",
                 "Maya", "Noah", "Olive", "Pete", "Quinn", "Rosa", "Sam", "Tara", "Uma", "Vic", "Will", "Zoe"]
        last = ["Adams", "Brook", "Chen", "Diaz", "Evans", "Fox", "Gray", "Hill", "Ito", "Jones", "Khan", "Lopez"]

        def one(n: int) -> None:
            name = None if n % 25 == 7 else f"{first[n % len(first)]} {last[(n * 7) % len(last)]}"
            price = self.cur_b if n % 10 == 3 else self.cur_a
            qty = 1 if n % 6 else (2 + n % 3)
            c = self.customer(1000 + n, name)  # 1000+: clear of the special cases (501-961)
            self.sub("plain (moves)", c, [{"price": price, "quantity": qty}])

        with ThreadPoolExecutor(6) as pool:
            list(pool.map(one, range(count)))

    def specials(self) -> None:
        n = 500
        for i in range(2):
            n += 1
            s = self.sub("cancels at period end (moves)", self.customer(n, f"Cancel Later {i + 1}"),
                         [{"price": self.cur_a}])
            call(stripe.Subscription.modify, s, cancel_at_period_end=True)
        for i in range(2):
            n += 1
            self.sub("multi-item (only Pro moves)", self.customer(n, f"Multi Item {i + 1}"),
                     [{"price": self.cur_a}, {"price": self.addon, "quantity": 3}])
        for i in range(3):
            n += 1
            self.sub("trialing (review unless trials ticked)", self.customer(n, f"Trial User {i + 1}"),
                     [{"price": self.cur_a}], trial_period_days=14)
        n += 1
        self.sub("both prices (review)", self.customer(n, "Both Prices"), [{"price": self.cur_a}, {"price": self.new}])
        n += 1
        self.sub("two current prices (review)", self.customer(n, "Two Current"),
                 [{"price": self.cur_a}, {"price": self.cur_b}])
        n += 1
        s = self.sub("schedule (review)", self.customer(n, "Has Schedule"), [{"price": self.cur_a}])
        call(stripe.SubscriptionSchedule.create, from_subscription=s)
        for i in range(2):
            n += 1
            self.sub("discount, different product (review)", self.customer(n, f"Discount Friend {i + 1}"),
                     [{"price": self.cur_a}], discounts=[{"coupon": self.coupon}])
        n += 1
        self.pending_update(n)
        n += 1
        self.automatic_tax(n)
        n += 1
        s = self.sub("canceled (not scanned)", self.customer(n, "Already Canceled"), [{"price": self.cur_a}])
        call(stripe.Subscription.cancel, s)
        n += 1
        self.sub("already on new price (not scanned)", self.customer(n, "Already New"), [{"price": self.new}])

    def pending_update(self, n: int) -> None:
        c = self.customer(n, "Pending Update")
        s = self.sub("pending update (review)", c, [{"price": self.cur_a}])
        bad = call(stripe.PaymentMethod.attach, "pm_card_chargeCustomerFail", customer=c).id
        call(stripe.Subscription.modify, s, default_payment_method=bad)
        item = call(stripe.Subscription.retrieve, s)["items"]["data"][0]["id"]
        try:
            call(stripe.Subscription.modify, s, items=[{"id": item, "quantity": 2}],
                 proration_behavior="always_invoice", payment_behavior="pending_if_incomplete")
        except stripe.CardError:
            pass  # expected: the payment fails and the update stays pending
        if not get(call(stripe.Subscription.retrieve, s), "pending_update"):
            self.skipped["pending update"] = "Stripe didn't leave a pending update"

    def automatic_tax(self, n: int) -> None:
        try:
            call(stripe.tax.Settings.modify, head_office={"address": {
                "line1": "1 Market St", "city": "San Francisco", "state": "CA", "postal_code": "94105",
                "country": "US"}}, defaults={"tax_behavior": "exclusive", "tax_code": "txcd_10103001"})  # SaaS, business use
            c = self.customer(n, "Auto Tax", address={"line1": "1 Main St", "city": "Austin", "state": "TX",
                                                      "postal_code": "78701", "country": "US"})
            self.sub("automatic tax (review: new price has no tax setting)", c, [{"price": self.cur_a}],
                     automatic_tax={"enabled": True})
        except stripe.StripeError as e:
            self.skipped["automatic tax"] = str(e.user_message or e)

    # -- test clocks: past_due and paused

    def clocks(self) -> None:
        now = int(time.time())
        # past_due: renewal payment fails
        clock = call(stripe.test_helpers.TestClock.create, frozen_time=now, name=f"pm-seed {self.tag} past_due")
        c = self.customer(900, "Past Due", test_clock=clock.id)
        s = self.sub("past_due (review)", c, [{"price": self.cur_a}])
        bad = call(stripe.PaymentMethod.attach, "pm_card_chargeCustomerFail", customer=c).id
        call(stripe.Subscription.modify, s, default_payment_method=bad)
        self.advance(clock.id, now + 32 * 86400)
        # paused: trial ends with no payment method
        clock2 = call(stripe.test_helpers.TestClock.create, frozen_time=now, name=f"pm-seed {self.tag} paused")
        c2 = self.customer(901, "Paused Trial", card=False, test_clock=clock2.id)
        s2 = self.sub("paused (review)", c2, [{"price": self.cur_a}], trial_period_days=3,
                      trial_settings={"end_behavior": {"missing_payment_method": "pause"}},
                      payment_settings={"save_default_payment_method": "on_subscription"})
        self.advance(clock2.id, now + 4 * 86400)
        for sid, want in ((s, "past_due"), (s2, "paused")):
            got = call(stripe.Subscription.retrieve, sid).status
            if got != want:
                self.skipped[want] = f"subscription is {got}, not {want}"

    @staticmethod
    def advance(clock_id: str, to: int) -> None:
        call(stripe.test_helpers.TestClock.advance, clock_id, frozen_time=to)
        for _ in range(120):
            if call(stripe.test_helpers.TestClock.retrieve, clock_id).status == "ready":
                return
            time.sleep(2)
        raise RuntimeError("test clock didn't finish advancing")


def cmd_seed(args) -> None:
    existing = [p for p in seed_objects(all_of(stripe.Product.list, active=True))]
    if existing:
        sys.exit(f"A seed already exists (tag {existing[0].metadata['pm_seed']}). Run cleanup first.")
    tag = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    s = Seeder(tag)
    t0 = time.monotonic()
    print(f"Seeding tag {tag}…", flush=True)
    s.catalog()
    print("  prices and coupon created", flush=True)
    s.specials()
    print("  special cases created", flush=True)
    s.clocks()
    print("  test-clock cases created", flush=True)
    print(f"  creating {args.plain} plain subscriptions…", flush=True)
    s.plain(args.plain)
    print(f"Done in {time.monotonic() - t0:.0f}s.")
    for scenario, ids in s.made.items():
        print(f"  {len(ids):4}  {scenario}")
    for what, why in s.skipped.items():
        print(f"  NOT CREATED  {what}: {why}")
    print(f"\nPrices: current {s.cur_a} ($10) and {s.cur_b} ($12) -> new {s.new} ($15, product Pro plan 2027)")


def cmd_add_auto_tax(args) -> None:
    """Add only the automatic-tax case to an existing seed (e.g. after enabling Stripe Tax)."""
    prices = [p for p in seed_objects(all_of(stripe.Price.list, active=True))
              if p.nickname == "Pro monthly" and p.currency == "usd"]
    if len(prices) != 1:
        sys.exit("No seed found (or more than one). Run seed first.")
    s = Seeder(seed_tag(prices[0]))
    s.cur_a = prices[0].id
    s.automatic_tax(950)
    print(s.made or f"NOT CREATED: {s.skipped}")


def cmd_add_trial_endings(args) -> None:
    """past_due and paused without test clocks (the list API hides test-clock subscriptions, so
    the app can't see those): trials that end in ~90 s, one with a declining card, one with none."""
    prices = [p for p in seed_objects(all_of(stripe.Price.list, active=True))
              if p.nickname == "Pro monthly" and p.currency == "usd"]
    if len(prices) != 1:
        sys.exit("No seed found (or more than one). Run seed first.")
    s = Seeder(seed_tag(prices[0]))
    end = int(time.time()) + 90
    c = s.customer(960, "Card Declines", card=False)
    bad = call(stripe.PaymentMethod.attach, "pm_card_chargeCustomerFail", customer=c).id
    call(stripe.Customer.modify, c, invoice_settings={"default_payment_method": bad})
    past_due = s.sub("past_due after trial (review)", c, [{"price": prices[0].id}], trial_end=end)
    c2 = s.customer(961, "Trial Paused", card=False)
    paused = s.sub("paused after trial (review)", c2, [{"price": prices[0].id}], trial_end=end,
                   trial_settings={"end_behavior": {"missing_payment_method": "pause"}})
    print(f"Created {past_due} and {paused}; trials end at {end}. Check with `status` in a few minutes.")


# ---------------------------------------------------------------------------- after the run

def seed_subscriptions():
    for status in ("all",):
        for sub in all_of(stripe.Subscription.list, status=status):
            if seed_tag(sub):
                yield sub


def cmd_snapshot(args) -> None:
    snap = {s.id: s.latest_invoice for s in seed_subscriptions()}
    Path(args.file).write_text(json.dumps({"taken": int(time.time()), "latest_invoice": snap}))
    print(f"Recorded {len(snap)} seed subscriptions.")


def cmd_check(args) -> None:
    before = json.loads(Path(args.file).read_text())
    subs = list(seed_subscriptions())
    changed = [s.id for s in subs if s.latest_invoice != before["latest_invoice"].get(s.id)]
    customers = {s.customer for s in subs}
    pending = [ii.id for ii in all_of(stripe.InvoiceItem.list, pending=True) if ii.customer in customers]
    print(f"Subscriptions with a new invoice since the snapshot: {len(changed)} {changed[:10]}")
    for sid in changed[:10]:  # a trial ending after the snapshot makes one too: look at the reason and time
        inv = call(stripe.Invoice.retrieve, next(s for s in subs if s.id == sid).latest_invoice)
        made = datetime.fromtimestamp(inv.created, timezone.utc).strftime("%H:%M:%S UTC")
        print(f"  {sid}: {inv.billing_reason}, {inv.amount_due} {inv.currency}, created {made}")
    print(f"Pending invoice items (proration) on seed subscriptions: {len(pending)}")
    sys.exit(1 if changed or pending else 0)


def cmd_status(args) -> None:
    counts: dict[tuple, int] = {}
    for s in seed_subscriptions():
        prices = tuple(sorted(i.price.id for i in s["items"].data))
        counts[(s.status, prices)] = counts.get((s.status, prices), 0) + 1
    for (status, prices), n in sorted(counts.items()):
        print(f"  {n:4}  {status:10} {', '.join(prices)}")


def cmd_cleanup(args) -> None:
    n = 0
    for clock in all_of(stripe.test_helpers.TestClock.list):
        if (clock.name or "").startswith("pm-seed"):
            call(stripe.test_helpers.TestClock.delete, clock.id)  # deletes its customers too
            n += 1
    customers = [c.id for c in seed_objects(all_of(stripe.Customer.list))]
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda cid: call(stripe.Customer.delete, cid), customers))  # cancels their subscriptions
    for p in seed_objects(all_of(stripe.Price.list, active=True)):
        call(stripe.Price.modify, p.id, active=False)
    for p in seed_objects(all_of(stripe.Product.list, active=True)):
        call(stripe.Product.modify, p.id, active=False)
    for c in seed_objects(all_of(stripe.Coupon.list)):
        call(stripe.Coupon.delete, c.id)
    for m in all_of(stripe.billing.Meter.list, status="active"):
        if m.event_name.startswith("pm_seed_"):
            call(stripe.billing.Meter.deactivate, m.id)
    print(f"Deleted {len(customers)} customers and {n} test clocks; archived seed prices and products.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--key-file", required=True, help="file holding a sandbox key (sk_test_ or rk_test_)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed").add_argument("--plain", type=int, default=PLAIN, metavar="N",
                                        help=f"plain subscriptions that move (default {PLAIN})")
    sub.add_parser("add-auto-tax")
    sub.add_parser("add-trial-endings")
    for name in ("snapshot", "check"):
        sub.add_parser(name).add_argument("file")
    sub.add_parser("status")
    sub.add_parser("cleanup")
    args = p.parse_args()
    load_key(args.key_file)
    {"seed": cmd_seed, "add-auto-tax": cmd_add_auto_tax, "add-trial-endings": cmd_add_trial_endings, "snapshot": cmd_snapshot, "check": cmd_check, "status": cmd_status,
     "cleanup": cmd_cleanup}[args.cmd](args)


if __name__ == "__main__":
    main()
