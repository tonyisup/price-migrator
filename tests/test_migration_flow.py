"""Milestone 5: the preview tables, test batch, typed confirmation, stop/resume, report and CSV."""
import csv
import io
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from pricemigrate import secrets as keychain
from pricemigrate.jobs import Jobs
from pricemigrate.store import Store
from pricemigrate.web.app import create_app
from pricemigrate.web.exports import safe
from pricemigrate.web.security import Security

PORT = 8767
BASE = f"http://127.0.0.1:{PORT}"
KEY = "rk_test_51FlowTestKeyAbcdef0123456789xyz"
LIVE_KEY = "rk_" + "live_51FlowLiveKeyAbcdef0123456789xyz"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "pm.db")
    yield s
    s.close()


@pytest.fixture
def app(store, memory_keyring, fake):
    return create_app(store, Jobs(store, keychain.io_for), Security(port=PORT))


@pytest.fixture
def client(app):
    with TestClient(app, base_url=BASE) as c:
        c.get(f"/auth?token={app.state.security.token}", follow_redirects=False)
        yield c


def post(client, app, path, **data):
    data["csrf_token"] = app.state.security.csrf
    return client.post(path, headers={"origin": BASE}, data=data, follow_redirects=False)


def previewed(app, store, fake, live=False, current=("price_old",), new="price_new"):
    """A saved connection (key in the in-memory Keychain) and a finished preview."""
    if live:
        for p in fake.prices.values():
            p["livemode"] = True
    cid = store.add_connection("Shop", live)
    keychain.set_key(str(cid), LIVE_KEY if live else KEY)
    snap = lambda pid: {"id": pid}
    mid = store.create_migration(cid, snap(new), [snap(p) for p in current], ["active"])
    app.state.jobs.start_preview(mid)
    app.state.jobs.wait(5)
    assert store.get_migration(mid)["state"] == "previewed", store.get_migration(mid)
    return mid


def run(client, app, mid, wait=True, **data):
    data.setdefault("after", str(len(app.state.store.runs(mid))))  # what the page would have rendered
    r = post(client, app, f"/migrations/{mid}/run", **data)
    if wait:
        app.state.jobs.wait(5)
    return r


def flat(text):
    """Page text with whitespace collapsed, so assertions don't depend on template layout."""
    return " ".join(text.split())


def page(client, mid, query=""):
    return flat(client.get(f"/migrations/{mid}{query}").text)


def read_csv(r):
    assert r.text.startswith("﻿")
    return list(csv.reader(io.StringIO(r.text[1:])))


# ---------------------------------------------------------------------------- preview page

def test_preview_page(app, client, store, fake):
    fake.sub("sub_a", "price_old")
    fake.sub("sub_b", "price_old", cancel_at_period_end=True)
    fake.sub("sub_c", "price_old", schedule="sched_1")
    mid = previewed(app, store, fake)
    html = page(client, mid)  # opens on the preview step
    assert 'aria-current="step"' in html and "Who will move" in html
    assert "$10.00 / month → $15.00 / month · nothing has changed in Stripe yet" in html
    assert "<b>2</b><span>customers will move at their next renewal</span>" in html
    assert "<b>1</b><span>needs your review: left alone</span>" in html and "already on the new price" not in html
    assert "2 to move · 1 to review" in html  # the rail
    assert "Nobody is charged today" in html
    assert "Will move · 2" in html and "Needs review · 1" in html  # the tabs
    assert "Name cus_sub_a" in html and "cus_sub_a@example.com" in html and "2026-01-01" in html
    assert "$10.00 → <strong>$15.00</strong>" in html and "cancels then" in html
    assert "Also move customers in a free trial" in html
    assert f'href="/migrations/{mid}?step=batch">Continue to the test batch' in html
    assert 'action="/migrations/%d/run' % mid not in html  # moving is on the next step

    review = page(client, mid, "?tab=review")
    assert "scheduled change" in review  # the plain-language review reason
    assert 'href="https://dashboard.stripe.com/test/subscriptions/sub_c"' in review

    batch = page(client, mid, "?step=batch")
    assert "Move a test batch" in batch and 'value="2"' in batch  # batch = min(5, 2)
    assert "Type" not in batch  # no typed confirmation in Practice mode
    # A step the migration hasn't reached falls back to the current one.
    assert "Who will move" in page(client, mid, "?step=report") and "Who will move" in page(client, mid, "?step=x")


def test_tables_filter_sort_and_page(app, client, store, fake):
    for n in range(230):
        fake.sub(f"sub_{n:03}", "price_old")
    fake.names["cus_sub_007"] = "Zelda Ortiz"
    mid = previewed(app, store, fake)
    html = page(client, mid)
    assert "230 customers." in html and "Page 1 of 5" in html and html.count("Show in Stripe") == 50
    r = flat(client.get(f"/migrations/{mid}?q=zelda", headers={"hx-request": "true"}).text)
    assert "Showing 1 of 230." in r and "Zelda Ortiz" in r
    body = page(client, mid, "?sort=customer&dir=desc").split('id="plan-table"')[1]
    assert body.index("Zelda Ortiz") < body.index("Name cus_sub_229")
    r = page(client, mid, "?page=5")
    assert "Page 5 of 5" in r and "Name cus_sub_229" in r
    assert client.get(f"/migrations/{mid}?page=99&sort=nonsense&dir=x").status_code == 200


def test_review_filter_by_sentence(app, client, store, fake):
    fake.sub("sub_t1", "price_old", status="trialing")
    fake.sub("sub_t2", "price_old", status="trialing")
    fake.sub("sub_p", "price_old", status="paused")
    mid = previewed(app, store, fake)
    html = page(client, mid, "?tab=review")
    assert "in a free trial, which you didn&#39;t choose to move. (2)" in html
    assert "paused, which you didn&#39;t choose to move. (1)" in html
    r = flat(client.get(f"/migrations/{mid}?" + urlencode(
        {"tab": "review", "reason": "This subscription is paused, which you didn't choose to move."}),
        headers={"hx-request": "true"}).text)
    assert "Showing 1 of 3." in r and "cus_sub_p" in r and "cus_sub_t1" not in r


def test_trial_checkbox_reruns_the_preview(app, client, store, fake):
    fake.sub("sub_a", "price_old")
    fake.sub("sub_t", "price_old", status="trialing")
    mid = previewed(app, store, fake)
    assert store.get_migration(mid)["preview_counts"]["needs_review"] == 1
    assert post(client, app, f"/migrations/{mid}/statuses", trialing="yes").status_code == 303
    app.state.jobs.wait(5)
    m = store.get_migration(mid)
    assert m["statuses"] == ["active", "trialing"] and m["preview_counts"]["to_update"] == 2
    assert "and customers in a free trial" in page(client, mid, "?step=prices")
    post(client, app, f"/migrations/{mid}/statuses")  # unticked
    app.state.jobs.wait(5)
    assert store.get_migration(mid)["statuses"] == ["active"]


# ---------------------------------------------------------------------------- run

def test_test_batch_then_the_rest(app, client, store, fake):
    for n in range(7):
        fake.sub(f"sub_{n}", "price_old")
    mid = previewed(app, store, fake)

    r = run(client, app, mid, kind="rest")
    assert r.status_code == 400 and "Start with a test batch" in flat(r.text) and fake.calls["modify"] == []

    assert run(client, app, mid, kind="batch", batch_size="3").status_code == 303
    assert fake.modified_ids() == ["sub_0", "sub_1", "sub_2"]
    m = store.get_migration(mid)
    assert m["state"] == "stopped"
    html = page(client, mid)  # opens on the test batch step
    assert "Check the test batch" in html and "These 3 customers were in the test batch" in html
    batch = html.split('id="batch"')[1].split("</section>")[0]
    assert batch.count("Moved</span>") == 3
    assert "3 moved, check them" in html and "Paused" not in html  # the rail
    assert 'name="checked" value="yes" required' in html and "Continue: move the other 4" in html
    assert "Run finished." not in html and "Check the results" not in html  # the batch list says it all

    rest = page(client, mid, "?step=rest&checked=yes")  # where Continue goes
    assert "Move the rest" in rest and "4 customers from the preview haven&#39;t been moved yet" in rest
    assert '<input type="hidden" name="checked" value="yes">' in rest and "Move 4 customers" in rest
    # Without the tick (e.g. an old link), the box is on the form instead.
    assert 'name="checked" value="yes" required' in page(client, mid, "?step=rest")

    r = run(client, app, mid, kind="rest")
    assert r.status_code == 400 and "Tick the box" in r.text and len(fake.calls["modify"]) == 3

    assert run(client, app, mid, kind="rest", checked="yes").status_code == 303
    assert len(fake.modified_ids()) == 7
    m = store.get_migration(mid)
    assert m["state"] == "verified"
    html = page(client, mid)
    assert "<strong>7</strong> of 7 customers in the plan are now on the new price" in html
    assert "All 7 on the new price" in html  # the rail
    activity = page(client, mid, "?step=activity")
    assert "Test batch of 3" in activity and "Finished" in activity
    assert 'action="/migrations/%d/run' % mid not in html  # nothing left to run


def test_batch_size_is_validated_and_capped(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    fake.sub("sub_2", "price_old")
    mid = previewed(app, store, fake)
    for bad in ("", "0", "-1", "two"):
        r = run(client, app, mid, kind="batch", batch_size=bad)
        assert r.status_code == 400 and "at least 1" in r.text
    assert fake.calls["modify"] == []
    run(client, app, mid, kind="batch", batch_size="50")
    assert len(fake.modified_ids()) == 2 and store.get_migration(mid)["state"] == "verified"


def test_live_needs_the_typed_count(app, client, store, fake):
    for n in range(4):
        fake.sub(f"sub_{n}", "price_old")
    mid = previewed(app, store, fake, live=True)
    html = page(client, mid)
    assert "banner-live" in html
    assert "To confirm, type the number in the batch" in page(client, mid, "?step=batch")
    for typed in ("", "3", "4", " 2x"):
        r = run(client, app, mid, kind="batch", batch_size="2", confirm_count=typed)
        assert r.status_code == 400 and "type the number of customers to move: 2" in r.text
    assert fake.calls["modify"] == []
    run(client, app, mid, kind="batch", batch_size="2", confirm_count=" 2 ")
    assert len(fake.modified_ids()) == 2
    r = run(client, app, mid, kind="rest", checked="yes", confirm_count="4")
    assert r.status_code == 400 and "type the number of customers to move: 2" in r.text
    run(client, app, mid, kind="rest", checked="yes", confirm_count="2")
    assert len(fake.modified_ids()) == 4


def test_stop_and_resume(app, client, store, fake):
    for n in range(6):
        fake.sub(f"sub_{n}", "price_old")
    mid = previewed(app, store, fake)
    run(client, app, mid, kind="batch", batch_size="1")
    fake.hook = lambda endpoint, *a: endpoint == "modified" and len(fake.calls["modify"]) == 3 and app.state.jobs.stop()
    run(client, app, mid, kind="rest", checked="yes")
    assert store.get_migration(mid)["state"] == "stopped" and len(fake.modified_ids()) == 3
    fake.hook = None
    html = page(client, mid)
    assert ">Resume<" in html and 'name="checked"' not in html and "Paused · 3 left" in html
    assert "Stopped by you" in page(client, mid, "?step=activity")
    assert "Check the results" not in html  # resuming is the next step
    assert run(client, app, mid, kind="rest").status_code == 303
    assert sorted(fake.modified_ids()) == [f"sub_{n}" for n in range(6)]  # each exactly once
    assert store.get_migration(mid)["state"] == "verified"


def test_failures_are_shown_and_retried(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    fake.sub("sub_2", "price_old")
    fake.fail["sub_1"] = "invalid"
    mid = previewed(app, store, fake)
    run(client, app, mid, kind="batch", batch_size="2")
    batch = page(client, mid, "?step=batch")
    assert "Some of the test batch failed" in batch and "Stripe refused the request" in batch
    html = page(client, mid)  # the batch was everyone, so it opens on the report
    assert "Try again" in html and "1 customer from the preview was not moved" in html
    assert "<strong>1</strong> is not on the new price" in html  # the report
    del fake.fail["sub_1"]
    run(client, app, mid, kind="rest", checked="yes")
    assert store.outcome_counts(mid) == {"updated": 2}


def test_run_refused_while_busy_or_before_preview(app, client, store, fake, monkeypatch):
    fake.sub("sub_1", "price_old")
    mid = previewed(app, store, fake)
    monkeypatch.setattr(type(app.state.jobs), "busy", property(lambda self: True))
    r = run(client, app, mid, wait=False, kind="batch", batch_size="1")
    assert r.status_code == 409 and "already running" in r.text
    r = post(client, app, f"/migrations/{mid}/statuses", trialing="yes")
    assert r.status_code == 409 and store.get_migration(mid)["statuses"] == ["active"]
    draft = store.create_migration(1, {"id": "price_new"}, [{"id": "price_old"}], ["active"])
    r = run(client, app, draft, wait=False, kind="batch", batch_size="1")
    assert r.status_code == 409 and "Preview it first" in r.text


def test_trial_option_locked_after_a_run(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    mid = previewed(app, store, fake)
    run(client, app, mid, kind="batch", batch_size="1")
    assert "Also move customers in a free trial" not in page(client, mid)
    assert post(client, app, f"/migrations/{mid}/statuses", trialing="yes").status_code == 409


def test_check_again(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    mid = previewed(app, store, fake)
    run(client, app, mid, kind="batch", batch_size="1")
    first = store.get_report(mid)["generated_at"]
    fake.set_item_price("sub_1", 0, "price_old")  # someone changed it back in Stripe
    assert post(client, app, f"/migrations/{mid}/verify").status_code == 303
    app.state.jobs.wait(5)
    assert store.get_report(mid)["counts"]["not_migrated"] == 1
    assert len(store.events(mid, "verify")) == 2 and store.get_report(mid)["generated_at"] >= first
    home = flat(client.get("/").text)  # the history shows what the check found, not only the run
    assert "1 of 1 moved" in home and "The check found 1 not on the new price." in home


def test_home_links_to_the_migration(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    mid = previewed(app, store, fake)
    assert f'href="/migrations/{mid}"' in client.get("/").text


# ---------------------------------------------------------------------------- CSV

def test_csv_exports(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    fake.sub("sub_2", "price_old", schedule="sched_1")
    fake.names["cus_sub_1"] = '=HYPERLINK("http://evil.example","click")'
    mid = previewed(app, store, fake)
    assert client.get(f"/migrations/{mid}/report.csv").status_code == 404

    r = client.get(f"/migrations/{mid}/customers.csv")
    assert r.headers["content-type"].startswith("text/csv")
    assert r.headers["content-disposition"].startswith(f'attachment; filename="price-change-{mid}-customers-to-move-')
    rows = read_csv(r)
    assert rows[0][:5] == ["Customer name", "Email", "Status", "Current price", "New price"]
    assert rows[1][0].startswith("'=HYPERLINK") and rows[1][3:5] == ["$10.00", "$15.00"]
    assert rows[1][8] == "Not moved yet" and rows[1][-1] == "https://dashboard.stripe.com/test/subscriptions/sub_1"

    rows = read_csv(client.get(f"/migrations/{mid}/review.csv"))
    assert rows[1][3].startswith("This subscription has a scheduled change") and rows[1][5] == "schedule"

    run(client, app, mid, kind="batch", batch_size="1")
    rows = read_csv(client.get(f"/migrations/{mid}/customers.csv"))
    assert rows[1][8] == "Moved"
    rows = read_csv(client.get(f"/migrations/{mid}/report.csv"))
    results = {row[7]: row[2] for row in rows[1:]}
    assert results == {"sub_1": "On the new price", "sub_2": "Still on the current price"}


@pytest.mark.parametrize("value,expected", [
    ("=1+1", "'=1+1"), ("+1", "'+1"), ("-1", "'-1"), ("@SUM(A1)", "'@SUM(A1)"), ("\t=x", "'\t=x"),
    ("Ann", "Ann"), (None, ""), (True, "yes"), (3, "3"), ("$10.00", "$10.00"),
])
def test_csv_cells_are_never_formulas(value, expected):
    assert safe(value) == expected


def test_live_links_go_to_live_dashboard(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    mid = previewed(app, store, fake, live=True)
    html = page(client, mid)
    assert 'href="https://dashboard.stripe.com/subscriptions/sub_1"' in html and "/test/" not in html


def test_double_submit_never_runs_twice(app, client, store, fake):
    for n in range(10):
        fake.sub(f"sub_{n}", "price_old")
    mid = previewed(app, store, fake, live=True)
    form = {"kind": "batch", "batch_size": "2", "confirm_count": "2", "after": "0"}
    run(client, app, mid, **form)
    r = run(client, app, mid, **form)  # the same form again, after the batch finished
    assert r.status_code == 400 and "out of date" in r.text
    assert len(fake.modified_ids()) == 2 and len(store.runs(mid)) == 1
    html = page(client, mid)
    assert 'name="after" value="1"' in html


def test_resubmit_while_running_shows_progress(app, client, store, fake):
    import threading
    for n in range(3):
        fake.sub(f"sub_{n}", "price_old")
    mid = previewed(app, store, fake)
    gate = threading.Event()
    fake.hook = lambda endpoint, *a: endpoint == "modify" and gate.wait(5)
    run(client, app, mid, wait=False, kind="batch", batch_size="1", after="0")
    r = run(client, app, mid, wait=False, kind="batch", batch_size="1", after="0")
    assert r.status_code == 303 and r.headers["location"] == f"/migrations/{mid}"
    assert "job-phase" in client.get(f"/migrations/{mid}").text
    gate.set()
    app.state.jobs.wait(5)
    assert len(fake.modified_ids()) == 1


def test_page_right_after_move_shows_the_run_it_started(app, client, store, fake):
    # The run's start is recorded only after a Stripe call (the new price is checked again), so
    # the page shown right after Move must ask the job which kind of run it is, not the records.
    import threading
    for n in range(4):
        fake.sub(f"sub_{n}", "price_old")
    mid = previewed(app, store, fake)
    run(client, app, mid, kind="batch", batch_size="1")
    gate = threading.Event()
    fake.hook = lambda endpoint, *a: endpoint == "price" and gate.wait(5)
    run(client, app, mid, wait=False, kind="rest", checked="yes")
    try:
        assert len(store.runs(mid)) == 1  # the new run isn't recorded yet
        html = page(client, mid)
        assert "Moving customers…" in html and "Moving the test batch" not in html
    finally:
        gate.set()
        app.state.jobs.wait(5)
    assert len(fake.modified_ids()) == 4


def test_table_controls_swap_only_their_table(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    fake.sub("sub_2", "price_old", schedule="s")
    mid = previewed(app, store, fake)
    html = client.get(f"/migrations/{mid}?q=x&rq=y").text
    assert 'hx-select="#plan-table" hx-target="#plan-table" hx-swap="outerHTML" hx-push-url="true"' in html
    assert 'hx-select="#lists" hx-target="#lists"' in html  # the tabs swap the lists
    assert 'hx-select="#review-table" hx-target="#review-table"' in client.get(f"/migrations/{mid}?tab=review").text
    # each table's filter form keeps the other table's settings
    plan_form = html.split('id="plan-table"')[1].split("</form>")[0]
    assert 'name="rq" value="y"' in plan_form and 'name="q" value="x"' in plan_form
    assert plan_form.count('name="q"') == 1


def test_demo_round_trip_isolated_from_stripe(app, store, client, fake, memory_keyring, monkeypatch):
    from pricemigrate import demo
    monkeypatch.setattr(demo, "MOVE_DELAY", 0)
    store.add_connection("Real shop", True)
    monkeypatch.setattr(app.state.jobs, "io_for", lambda c: pytest.fail("demo requested credentials"))
    assert "Try with sample data" in client.get("/").text
    assert client.post("/demo").status_code == 403
    picker = post(client, app, "/demo").headers["location"]
    assert picker == "/connections/2/new"
    assert post(client, app, "/demo").headers["location"] == picker
    assert "Sample customers only" in client.get(picker).text
    for action in ("key", "remove"):
        assert post(client, app, f"/connections/2/{action}", api_key=KEY).status_code == 404
    def preview():
        r = post(client, app, "/connections/2/migrations", current=demo.CURRENT, new=demo.NEW)
        assert r.status_code == 303
        mid = int(r.headers["location"].split("/")[-1])
        job = app.state.jobs.wait(5)
        assert job.state == "done", job.error
        assert len(store.plan_rows(mid)) == 240 and len(store.review_rows(mid)) == 10
        return mid
    mid = preview()
    url = f"/migrations/{mid}"
    for suffix in ("", "?tab=review", "?step=batch", "/customers.csv", "/review.csv"):
        response = client.get(url + suffix)
        assert response.status_code == 200 and "dashboard.stripe.com" not in response.text
    assert run(client, app, mid, kind="batch", batch_size="5").status_code == 303
    assert store.outcome_counts(mid)["updated"] == 5
    assert "Price per seat" in client.get(url).text
    assert run(client, app, mid, kind="rest").status_code == 400
    assert run(client, app, mid, kind="rest", checked="yes").status_code == 303
    assert store.report_counts(mid)["migrated"] == 240
    report = client.get(url)
    assert "Demo complete" in report.text and "dashboard.stripe.com" not in report.text
    csv = client.get(url + "/report.csv")
    assert "demo-price-change" in csv.headers["content-disposition"] and "dashboard.stripe.com" not in csv.text
    assert preview() != mid
    assert "Real shop" in client.get("/").text
    assert not fake.opts and not memory_keyring.items


def test_stale_demo_controls_cannot_stop_a_different_job(app, client):
    from pricemigrate.jobs import Job
    job = Job(id=2, kind="run", migration_id=42)
    app.state.jobs.current = job
    assert post(client, app, "/jobs/stop?migration_id=41").status_code == 409
    assert not job.stopping
    r = client.get("/jobs/current?migration_id=41", headers={"hx-request": "true"})
    assert r.headers["hx-refresh"] == "true" and "Stop" not in r.text
    assert post(client, app, "/jobs/stop?migration_id=42").status_code == 303
    assert job.stopping
