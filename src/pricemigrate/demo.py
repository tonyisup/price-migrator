"""Local sample subscriptions. This adapter has no SDK, network or credential access."""
from datetime import datetime, timezone
import time

from .core.rules import Abort

MOVE_DELAY = 0.065  # Leave time to try Stop and Resume.
CURRENT = "demo_monthly_10"
NEW = "demo_monthly_15"
FIRST = "Alex Ava Casey Dana Eli Erin Finn Harper Isla Jamie Jordan Kai Lee Maya Mia Noah Owen Quinn Remy Sam".split()
LAST = "Adams Bell Chen Cruz Diaz Evans Fox Green Hall Kim King Lane Patel Rivera Singh Wong".split()


def price(pid, amount, nickname):
    return dict(id=pid, type="recurring", active=True, livemode=False, currency="usd",
                unit_amount=amount, nickname=nickname, tax_behavior="exclusive",
                product=dict(id="demo_club", name="Book Club", active=True),
                recurring=dict(interval="month", interval_count=1, usage_type="licensed"))


class DemoIO:
    live = False

    def __init__(self, started=None, rows=()):
        self.prices = {CURRENT: price(CURRENT, 1000, "Original"), NEW: price(NEW, 1500, "New")}
        self.subs = {}
        if not started:  # The picker only needs the catalog.
            return
        epoch = int(datetime.fromisoformat(started).replace(tzinfo=timezone.utc).timestamp())
        # Each exercise starts fresh. Only its own committed moves survive a restart.
        moved = {r["subscription_id"] for r in rows if r["outcome"] == "updated"}
        for i in range(250):
            sid = f"demo_sub_{i+1:03}"
            first, last = FIRST[i % len(FIRST)], LAST[i // len(FIRST)]
            customer = dict(id=f"demo_customer_{i}", name=f"{first} {last}",
                            email=f"{first}.{last}@example.com".lower())
            item = dict(id=f"demo_item_{i}", price=self.prices[NEW if sid in moved else CURRENT],
                        quantity=3 if i % 9 == 0 else 1, current_period_end=epoch + (1 + i % 28) * 86400)
            status = {240: "past_due", 241: "paused", 242: "unpaid"}.get(i, "active")
            self.subs[sid] = dict(id=sid, customer=customer, items={"data": [item]},
                                  status="trialing" if i >= 245 else status,
                                  schedule="demo_schedule" if i == 243 else None,
                                  pending_update={"expires_at": epoch + 86400} if i == 244 else None)

    def retrieve_price(self, price_id):
        if price_id not in self.prices:
            raise Abort("Choose one of the sample prices.")
        return self.prices[price_id]

    def list_recurring_prices(self, include_archived=False):
        return self.prices.values()

    def list_subscriptions(self, status, price=None, expand_customer=False):
        for sub in self.subs.values():
            if sub["status"] == status and (not price or self.all_items(sub)[0]["price"]["id"] == price):
                yield sub

    def retrieve_subscription(self, subscription_id):
        return self.subs[subscription_id]

    def all_items(self, sub):
        return sub["items"]["data"]

    def set_item_price(self, subscription_id, item_id, new_price_id, idempotency_key, quantity=None):
        sub = self.retrieve_subscription(subscription_id)
        item = self.all_items(sub)[0]
        if item["id"] != item_id or new_price_id != NEW or quantity != item["quantity"]:
            raise Abort("Unexpected sample subscription change.")
        time.sleep(MOVE_DELAY)
        item["price"] = self.prices[NEW]
        return sub
