"""Port of ../scripts/tests/test_bulk.py: the reference scenarios, against the core package."""
import pytest
import stripe

from pricemigrate.core.executor import execute, idempotency_key, new_run_id, reload_config
from pricemigrate.core.planner import build_plan
from pricemigrate.core.rules import Abort
from pricemigrate.core.stripe_io import StripeIO
from pricemigrate.core.verifier import verify

CURRENT = ["price_old", "price_old_year"]


def reference_fixtures(fake):
    for n in range(230):                                        # pagination across 3 pages
        fake.sub(f"sub_ok{n:03d}", "price_old")
    fake.sub("sub_multi", "price_old", "price_addon")            # update the current-price item only
    fake.sub("sub_bigitems", "price_old", "price_addon", items_has_more=True)
    fake.sub("sub_done", "price_new")                            # not in the scan (price filter)
    fake.sub("sub_both", "price_old", "price_new")               # review
    fake.sub("sub_sched", "price_old", schedule="sub_sched_1")   # review
    fake.sub("sub_trial", "price_old", status="trialing")        # review (status)
    fake.sub("sub_year", "price_old_year")                       # review (interval)
    fake.sub("sub_pending", "price_old", pending_update={"expires_at": 1})
    fake.sub("sub_two_old", "price_old", "price_old_year")       # review (2 matching)
    fake.sub("sub_canceled", "price_old", status="canceled")     # not scanned
    for s in ("ratelimit", "invalid", "boom", "gone_later", "changed_later"):
        fake.sub(f"sub_x_{s}", "price_old")                      # sub_x_* sort after the test batch


def preview(io, new="price_new", current=CURRENT, statuses=("active",)):
    return build_plan(io, new, current, statuses)


def run(io, result, rows, run_id=None, **kw):
    pre = result.preflight
    cfg = reload_config(io, pre.new, [p["id"] for p in pre.current], result.statuses)
    events = []
    out = execute(io, cfg, rows, run_id or new_run_id(), on_event=events.append, **kw)
    return out, {e["subscription_id"]: e for e in events}


def test_preview_routes_every_case(fake, io):
    reference_fixtures(fake)
    progress = []
    result = build_plan(io, "price_new", CURRENT, ["active"], on_progress=progress.append)
    plan = {p["subscription_id"]: p for p in result.plan}
    review = {r["subscription_id"]: r for r in result.review}

    assert len(plan) == 230 + 2 + 5
    assert plan["sub_multi"]["item_id"] == "si_sub_multi_0"
    assert plan["sub_bigitems"]["item_id"] == "si_sub_bigitems_0" and fake.calls["item_list"] >= 1
    expected = {"sub_both": "both_prices", "sub_sched": "schedule", "sub_trial": "status_not_selected",
                "sub_year": "interval", "sub_pending": "pending_update", "sub_two_old": "ambiguous_item"}
    assert {s: review[s]["reason_code"] for s in expected} == expected
    assert set(review) == set(expected)
    assert "free trial" in review["sub_trial"]["reason_text"]
    assert "immediately" in review["sub_year"]["reason_text"]
    assert "sub_canceled" not in plan and "sub_canceled" not in review
    assert "sub_done" not in plan and result.already_on_new == []
    assert result.counts == {"scanned": 243, "to_update": 237, "already_on_new_price": 0, "needs_review": 6}
    assert progress[-1] == result.scanned == 243
    # Plain-language warning for a current price that can't be moved.
    assert any("will be listed for review" in w for w in result.preflight.warnings)

    row = plan["sub_ok000"]
    assert row == {"subscription_id": "sub_ok000", "customer_id": "cus_sub_ok000",
                   "customer_name": "Name cus_sub_ok000", "customer_email": "cus_sub_ok000@example.com",
                   "status": "active", "item_id": "si_sub_ok000_0", "old_price_id": "price_old",
                   "quantity": 2, "old_amount": 1000, "new_amount": 1500, "currency": "usd",
                   "next_renewal": "2026-01-01", "cancel_at_period_end": False}


def test_trialing_checkbox_includes_trials(fake, io):
    reference_fixtures(fake)
    result = preview(io, statuses=("active", "trialing"))
    assert "sub_trial" in {p["subscription_id"] for p in result.plan}


def test_already_on_new_price_is_skipped(fake, io):
    """Rule 2. The scan filters on the current price, so in practice this is hit during a run
    (already migrated); classify it directly too."""
    from pricemigrate.core.rules import Config, classify, price_snapshot
    sub = fake.sub("sub_done", "price_new", "price_addon")
    cfg = Config(new=price_snapshot(fake.prices["price_new"]), current_ids=frozenset({"price_old"}),
                 statuses=frozenset({"active"}))
    d = classify(sub, sub["items"]["_all"], cfg)
    assert d.kind == "skip" and d.reason.code == "already_on_new_price"


def test_full_lifecycle(fake, io):
    """Preview, changes in Stripe, test batch, full run with failures, re-run after a fix, verify."""
    reference_fixtures(fake)
    result = preview(io)

    # changes between preview and run
    fake.subs["sub_x_gone_later"]["status"] = "canceled"
    fake.set_item_price("sub_x_changed_later", 0, "price_addon")
    fake.fail.update({"sub_x_ratelimit": "ratelimit_once", "sub_x_invalid": "invalid", "sub_x_boom": "boom"})

    # test batch of 3
    batch, events = run(io, result, result.plan[:3])
    assert batch.counts == {"updated": 3, "skipped": 0, "review": 0, "failed": 0}
    batch_ids = [r["subscription_id"] for r in result.plan[:3]]
    assert fake.modified_ids() == batch_ids == ["sub_bigitems", "sub_multi", "sub_ok000"]

    # the rest
    run_id = new_run_id()
    full, res = run(io, result, result.plan, run_id=run_id)
    assert full.counts["failed"] == 2
    modify = fake.calls["modify"]
    assert all(p == "none" for _, _, p, _ in modify)
    # the current quantity is always sent: Stripe resets it to 1 on a price change without one
    assert all(items == [{"id": items[0]["id"], "price": "price_new", "quantity": 2}] for _, _, _, items in modify)
    assert all(i["quantity"] == 2 for s in fake.subs.values() for i in s["items"]["_all"])
    rl = [k for s, k, _, _ in modify if s == "sub_x_ratelimit"]
    assert rl == [idempotency_key(run_id, "sub_x_ratelimit", "si_sub_x_ratelimit_0")] * 2  # same key on retry
    assert res["sub_ok000"]["result"] == "skipped"  # done by the test batch
    assert res["sub_ok100"]["result"] == "updated"
    assert res["sub_x_ratelimit"]["result"] == "updated"
    assert res["sub_x_invalid"]["result"] == "failed" and "refused" in res["sub_x_invalid"]["detail"]
    assert not res["sub_x_invalid"].get("outcome_unknown")
    assert res["sub_x_boom"]["result"] == "failed" and "ValueError" in res["sub_x_boom"]["detail"]
    assert res["sub_x_gone_later"]["result"] == "review"
    assert res["sub_x_gone_later"]["detail"].startswith("Changed since the preview")
    assert res["sub_x_changed_later"]["result"] == "review"
    assert fake.subs["sub_multi"]["items"]["_all"][1]["price"]["id"] == "price_addon"
    assert fake.subs["sub_bigitems"]["items"]["_all"][0]["price"]["id"] == "price_new"
    first_keys = {k for _, k, _, _ in modify}

    # re-run after fixing: new idempotency keys, only the failed ones are written
    fake.fail.clear()
    n_before = len(modify)
    rerun, _ = run(io, result, result.plan)
    new_calls = fake.calls["modify"][n_before:]
    assert sorted(s for s, _, _, _ in new_calls) == ["sub_x_boom", "sub_x_invalid"]
    assert not {k for _, k, _, _ in new_calls} & first_keys
    assert rerun.counts["failed"] == 0

    # verify
    report = verify(io, "price_new", CURRENT, result.statuses, result.plan, review_count=len(result.review))
    c = report["counts"]
    assert c["planned"] == 237
    assert c["migrated"] == 235 and c["ended_since_preview"] == 1 and c["not_migrated"] == 1
    assert c["errors"] == 0
    # still on a current price in the selected statuses: the active review rows (not sub_trial)
    still = {r["subscription_id"] for r in report["still_on_current_price"]}
    assert still == {"sub_both", "sub_sched", "sub_year", "sub_pending", "sub_two_old"}
    assert c["total_on_new_price"] == 235 + 1 + 1  # + sub_done + sub_both
    bad = {o["subscription_id"]: o for o in report["outcomes"] if o["result"] != "migrated"}
    assert set(bad) == {"sub_x_gone_later", "sub_x_changed_later"}


def test_stop_flag_finishes_current_row_then_stops(fake, io):
    for n in range(10):
        fake.sub(f"sub_{n}", "price_old")
    result = preview(io, current=["price_old"])
    out, _ = run(io, result, result.plan, should_stop=lambda: len(fake.calls["modify"]) >= 4)
    assert out.stopped and out.counts["updated"] == 4 and len(fake.calls["modify"]) == 4
    # resume: a new run over every row; the 4 done are skipped, never written twice
    out2, res = run(io, result, result.plan)
    assert out2.counts == {"updated": 6, "skipped": 4, "review": 0, "failed": 0}
    assert len(fake.modified_ids()) == len(set(fake.modified_ids())) == 10


def test_connection_error_on_write_is_outcome_unknown(fake, io):
    fake.sub("sub_a", "price_old")
    fake.sub("sub_b", "price_old")
    fake.fail.update({"sub_a": "connection", "sub_b": "api_error_400"})
    result = preview(io, current=["price_old"])
    out, res = run(io, result, result.plan)
    assert res["sub_a"]["result"] == "failed" and res["sub_a"]["outcome_unknown"]
    assert "running again is safe" in res["sub_a"]["detail"]
    assert fake.modified_ids().count("sub_a") == 6  # MAX_RETRIES attempts, same key
    assert fake.modified_ids().count("sub_b") == 1  # a 4xx APIError is not retried
    assert not res["sub_b"].get("outcome_unknown")


def test_free_to_paid_and_discount_rules(fake, io):
    fake.sub("sub_free", "price_free")
    fake.sub("sub_disc", "price_old", discounts=["di_1"])
    fake.sub("sub_legacy_disc", "price_old", discount={"id": "di_2"})
    result = preview(io, current=["price_free", "price_old"])
    review = {r["subscription_id"]: r["reason_code"] for r in result.review}
    assert review == {"sub_free": "free_to_paid"}  # same product: the discount carries over

    result = preview(io, new="price_new_otherprod", current=["price_old"])
    review = {r["subscription_id"]: r["reason_code"] for r in result.review}
    assert review == {"sub_disc": "discount_product", "sub_legacy_disc": "discount_product"}


def test_item_discount_with_product_change(fake, io):
    s = fake.sub("sub_item_disc", "price_old")
    s["items"]["_all"][0]["discounts"] = ["di_3"]
    result = preview(io, new="price_new_otherprod", current=["price_old"])
    assert [r["reason_code"] for r in result.review] == ["discount_product"]


def test_other_incompatibilities(fake, io):
    fake.sub("sub_metered", "price_metered")
    fake.sub("sub_eur", "price_eur")
    fake.sub("sub_tax", "price_old", automatic_tax={"enabled": True})
    result = preview(io, current=["price_metered", "price_eur"])
    assert {r["subscription_id"]: r["reason_code"] for r in result.review} == \
        {"sub_metered": "usage_type", "sub_eur": "currency"}
    result = preview(io, new="price_new_notax", current=["price_old"])
    assert {r["subscription_id"]: r["reason_code"] for r in result.review} == {"sub_tax": "automatic_tax"}
    assert any("tax setting differs" in w for w in result.preflight.warnings)


def test_changed_item_since_preview_goes_to_review(fake, io):
    fake.sub("sub_swap", "price_old")
    result = preview(io, current=["price_old"])
    # Same price, but a different item now (removed and re-added in the Dashboard).
    fake.subs["sub_swap"]["items"]["_all"][0]["id"] = "si_other"
    _, res = run(io, result, result.plan)
    assert res["sub_swap"]["result"] == "review" and res["sub_swap"]["code"] == "changed_item"
    assert fake.calls["modify"] == []


def test_new_price_preflight(fake, io):
    fake.prices["price_archived"] = dict(fake.prices["price_new"], id="price_archived", active=False)
    fake.prices["price_once"] = dict(fake.prices["price_new"], id="price_once", type="one_time")
    for pid, words in (("price_archived", "archived"), ("price_once", "one-time")):
        with pytest.raises(Abort, match=words):
            preview(io, new=pid, current=["price_old"])
    with pytest.raises(Abort, match="at least one"):
        preview(io, current=[])
    with pytest.raises(Abort, match="can't also be"):
        preview(io, current=["price_new"])


def test_live_test_mismatch(fake):
    live = StripeIO("sk_live_x")
    assert live.live
    with pytest.raises(Abort, match="other mode"):
        build_plan(live, "price_new", ["price_old"])


def test_new_price_changed_since_preview_aborts_run(fake, io):
    fake.sub("sub_a", "price_old")
    result = preview(io, current=["price_old"])
    fake.prices["price_new"]["unit_amount"] = 2000
    with pytest.raises(Abort, match="since the preview"):
        run(io, result, result.plan)
    assert fake.calls["modify"] == []


def test_key_mode_and_repr():
    with pytest.raises(ValueError):
        StripeIO("pk_test_abc")
    assert StripeIO("rk_test_abc").live is False
    assert "abc" not in repr(StripeIO("rk_live_abc"))


def test_explain_error_redacts_keys():
    from pricemigrate.core.stripe_io import explain_error
    msg = explain_error(stripe.InvalidRequestError("Invalid API Key provided: sk_live_abcDEF123", param=None))
    assert "abcDEF123" not in msg and "sk_live_…" in msg


def test_quantity_is_kept_and_checked(fake):
    """Stripe resets an item's quantity to 1 when its price changes without one (seen in the
    sandbox acceptance run), so the current quantity is sent and checked after the write."""
    fake.sub("sub_a", "price_old")
    fake.sub("sub_b", "price_old")
    fake.subs["sub_a"]["items"]["_all"][0]["quantity"] = 7
    fake.fail["sub_b"] = "quantity_reset"
    io = StripeIO("rk_test_x")
    result = preview(io)
    out, res = run(io, result, result.plan)
    sent = {sid: items for sid, _, _, items in fake.calls["modify"]}
    assert sent["sub_a"] == [{"id": "si_sub_a_0", "price": "price_new", "quantity": 7}]
    assert fake.subs["sub_a"]["items"]["_all"][0]["quantity"] == 7
    assert res["sub_a"]["result"] == "updated"
    assert res["sub_b"]["result"] == "failed" and res["sub_b"]["code"] == "quantity_changed"
    assert "quantity 1 instead of 2" in res["sub_b"]["detail"]
    assert verify(io, "price_new", CURRENT, ("active",), result.plan, 0)["counts"]["not_migrated"] == 1
