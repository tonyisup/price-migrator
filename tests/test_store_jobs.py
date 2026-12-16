"""Test 3 (SPEC §11): store and jobs. Events committed per subscription, crash then resume with
no subscription updated twice, one job at a time."""
import collections
import os
import sqlite3
import stat
import threading

import pytest

from pricemigrate.core.stripe_io import StripeIO
from pricemigrate.jobs import JobBusy, Jobs
from pricemigrate.store import StateError, Store

from conftest import KEY


class Crash(BaseException):
    """Stands in for the process dying: not caught by the executor or the job runner."""


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "data" / "pricemigrate.db"


@pytest.fixture
def store(db_path):
    s = Store(db_path)
    yield s
    s.close()


def make_jobs(store):
    return Jobs(store, lambda conn: StripeIO(KEY))


@pytest.fixture
def jobs(store):
    return make_jobs(store)


def new_migration(store, current=("price_old",), new="price_new", statuses=("active",), livemode=False):
    cid = store.add_connection("Practice", livemode=livemode, keychain_account="1")
    return store.create_migration(cid, {"id": new}, [{"id": p} for p in current], list(statuses))


def seed(fake, n=10):
    for i in range(n):
        fake.sub(f"sub_{i:02d}", "price_old")
    fake.sub("sub_sched", "price_old", schedule="sched_1")


def finish(jobs):
    job = jobs.wait(10)
    assert not jobs.busy
    return job


def previewed(fake, store, jobs, n=10):
    seed(fake, n)
    mid = new_migration(store)
    jobs.start_preview(mid)
    job = finish(jobs)
    assert job.state == "done", job.error
    return mid


def raw(db_path):
    """A second, independent connection: sees only what was committed."""
    return sqlite3.connect(db_path)


# ---------------------------------------------------------------------------- store

def test_database_file_and_schema(store, db_path):
    if os.name != "nt":
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    assert store.schema_version == 1
    with raw(db_path) as c:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    store.close()
    assert Store(db_path).schema_version == 1  # reopening applies nothing twice


def test_events_are_append_only(store):
    mid = new_migration(store)
    store.append_event(mid, "r1", "run_start")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        with store.tx() as db:
            db.execute("UPDATE events SET result = 'x'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        with store.tx() as db:
            db.execute("DELETE FROM events")
    assert len(store.events(mid)) == 1


def test_connections_never_hold_a_key(store, db_path):
    store.add_connection("Live shop", livemode=True, keychain_account="7", account_name="Acme")
    with raw(db_path) as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(connections)")]
    assert not any("key" in col and col != "keychain_account" for col in cols)
    assert store.list_connections()[0]["livemode"] is True


# ---------------------------------------------------------------------------- preview

def test_preview_job_saves_rows(fake, store, jobs):
    mid = previewed(fake, store, jobs)
    m = store.get_migration(mid)
    assert m["state"] == "previewed" and m["error"] is None
    assert m["new_price"]["unit_amount"] == 1500  # full snapshot replaced the draft's {"id": ...}
    assert m["preview_counts"] == {"scanned": 11, "to_update": 10, "already_on_new_price": 0, "needs_review": 1}
    assert [r["subscription_id"] for r in store.plan_rows(mid)] == [f"sub_{i:02d}" for i in range(10)]
    assert [r["reason_code"] for r in store.review_rows(mid)] == ["schedule"]
    assert store.plan_rows(mid)[0]["customer_email"] == "cus_sub_00@example.com"
    assert jobs.current.done == 11


def test_re_preview_until_the_first_run(fake, store, jobs):
    mid = previewed(fake, store, jobs)
    store.set_statuses(mid, ["active", "trialing"])
    fake.sub("sub_trial", "price_old", status="trialing")
    jobs.start_preview(mid)
    finish(jobs)
    assert len(store.plan_rows(mid)) == 11

    jobs.start_run(mid, limit=1)
    finish(jobs)
    with pytest.raises(StateError):
        jobs.start_preview(mid)
    with pytest.raises(StateError):
        store.set_statuses(mid, ["active"])


def test_preview_failure_restores_state(fake, store, jobs):
    mid = new_migration(store, current=["price_new"])  # new price can't be a current price
    jobs.start_preview(mid)
    job = finish(jobs)
    assert job.state == "failed" and "can't also be" in job.error
    m = store.get_migration(mid)
    assert m["state"] == "draft" and "can't also be" in m["error"]


def test_mode_mismatch_is_refused(fake, store, jobs):
    mid = new_migration(store, livemode=True)  # a "Live" connection whose key is a test key
    jobs.start_preview(mid)
    assert "doesn't match" in finish(jobs).error


# ---------------------------------------------------------------------------- run

def test_test_batch_then_rest_then_auto_verify(fake, store, jobs):
    mid = previewed(fake, store, jobs)

    jobs.start_run(mid, limit=3)
    job = finish(jobs)
    assert job.state == "done" and job.counts["updated"] == 3
    assert store.get_migration(mid)["state"] == "stopped"  # unfinished: Resume
    assert store.outcome_counts(mid) == {"updated": 3, "pending": 7}

    jobs.start_run(mid)
    job = finish(jobs)
    assert job.counts == {"updated": 7, "skipped": 0, "review": 0, "failed": 0}  # only rows not yet updated
    m = store.get_migration(mid)
    assert m["state"] == "verified"
    report = store.get_report(mid)
    assert report["counts"]["migrated"] == 10 and report["counts"]["needs_review_from_preview"] == 1
    assert [e["kind"] for e in store.events(mid) if e["kind"] != "row"] == \
        ["preview", "run_start", "run_end", "run_start", "run_end", "verify"]
    runs = store.runs(mid)
    assert [r["limit"] for r in runs] == [3, None] and runs[1]["end"]["complete"] is True
    assert len(fake.modified_ids()) == len(set(fake.modified_ids())) == 10


def test_events_committed_per_subscription(fake, store, jobs, db_path):
    mid = previewed(fake, store, jobs)
    seen = []

    def hook(endpoint, *args):
        if endpoint == "modify":
            with raw(db_path) as c:  # what another process would see right now
                seen.append(c.execute("SELECT COUNT(*) FROM events WHERE kind = 'row'").fetchone()[0])

    fake.hook = hook
    jobs.start_run(mid)
    finish(jobs)
    assert seen == list(range(10))


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_crash_mid_run_then_resume(fake, store, jobs, db_path):
    mid = previewed(fake, store, jobs)

    def hook(endpoint, *args):
        # Stripe applied the 5th change, then the process died before recording it.
        if endpoint == "modified" and args[0] == "sub_04":
            raise Crash()

    fake.hook = hook
    jobs.start_run(mid)
    jobs.wait(10)
    fake.hook = None
    assert store.get_migration(mid)["state"] == "running"  # nobody cleaned up: like a real crash
    assert fake.subs["sub_04"]["items"]["_all"][0]["price"]["id"] == "price_new"
    store.close()

    # Restart.
    store2 = Store(db_path)
    assert store2.recover() == [mid]
    m = store2.get_migration(mid)
    assert m["state"] == "stopped" and "safe to resume" in m["error"]
    assert store2.runs(mid)[0]["end"] == {"interrupted": True, "ts": store2.runs(mid)[0]["end"]["ts"]}
    rows = [e for e in store2.events(mid) if e["kind"] == "row"]
    assert [e["subscription_id"] for e in rows] == ["sub_00", "sub_01", "sub_02", "sub_03"]

    jobs2 = make_jobs(store2)
    jobs2.start_run(mid)
    job = finish(jobs2)
    assert job.counts == {"updated": 5, "skipped": 1, "review": 0, "failed": 0}
    second = {e["subscription_id"]: e["result"] for e in store2.events(mid) if e["kind"] == "row"
              and e["run_id"] == job.run_id}
    assert second["sub_04"] == "skipped"  # re-checked in Stripe: already on the new price
    assert collections.Counter(fake.modified_ids()) == {f"sub_{i:02d}": 1 for i in range(10)}
    assert store2.get_migration(mid)["state"] == "verified"
    assert store2.get_report(mid)["counts"]["migrated"] == 10
    store2.close()


def test_stop_finishes_in_flight_then_resume(fake, store, jobs):
    mid = previewed(fake, store, jobs)

    def hook(endpoint, *args):
        if endpoint == "modify" and len(fake.calls["modify"]) == 3:
            jobs.stop()  # pressed during the 4th request: it completes and is recorded

    fake.hook = hook
    jobs.start_run(mid)
    job = finish(jobs)
    fake.hook = None
    assert job.state == "stopped" and job.counts["updated"] == 4
    assert store.get_migration(mid)["state"] == "stopped"
    assert store.outcome_counts(mid) == {"updated": 4, "pending": 6}
    assert store.runs(mid)[0]["end"]["stopped"] is True

    jobs.start_run(mid)
    assert finish(jobs).counts["updated"] == 6
    assert collections.Counter(fake.modified_ids()) == {f"sub_{i:02d}": 1 for i in range(10)}


def test_rerun_after_failure_retries_only_failed(fake, store, jobs):
    mid = previewed(fake, store, jobs)
    fake.fail["sub_05"] = "invalid"
    jobs.start_run(mid)
    job = finish(jobs)
    assert job.counts["failed"] == 1
    assert store.get_migration(mid)["state"] == "verified"
    assert store.get_report(mid)["counts"]["not_migrated"] == 1

    fake.fail.clear()
    n = len(fake.calls["modify"])
    jobs.start_run(mid)  # allowed from verified: re-runs every row not updated
    job = finish(jobs)
    assert fake.modified_ids(n) == ["sub_05"] and job.counts["updated"] == 1
    assert store.get_report(mid)["counts"]["migrated"] == 10


def test_price_changed_before_run_aborts_without_writing(fake, store, jobs):
    mid = previewed(fake, store, jobs)
    fake.prices["price_new"]["unit_amount"] = 9900
    jobs.start_run(mid)
    job = finish(jobs)
    assert job.state == "failed" and "since the preview" in job.error
    m = store.get_migration(mid)
    assert m["state"] == "previewed" and m["error"]  # nothing ran, so it can be previewed again
    assert not store.has_run(mid) and fake.calls["modify"] == []


def test_one_job_at_a_time(fake, store, jobs):
    mid = previewed(fake, store, jobs)
    other = new_migration(store)
    entered, release = threading.Event(), threading.Event()

    def hook(endpoint, *args):
        if endpoint == "retrieve":
            entered.set()
            release.wait(5)

    fake.hook = hook
    jobs.start_run(mid)
    assert entered.wait(5) and jobs.busy
    with pytest.raises(JobBusy):
        jobs.start_preview(other)
    with pytest.raises(JobBusy):
        jobs.start_verify(mid)
    assert store.get_migration(other)["state"] == "draft"  # refused before any state change
    release.set()
    fake.hook = None
    finish(jobs)


def test_run_refused_in_wrong_state(fake, store, jobs):
    mid = new_migration(store)
    with pytest.raises(StateError):
        jobs.start_run(mid)
    with pytest.raises(StateError):
        jobs.start_verify(mid)
    assert not jobs.busy


def test_recover_previewing(store):
    mid = new_migration(store)
    store.transition(mid, "previewing", ("draft",))
    assert store.recover() == [mid]
    assert store.get_migration(mid)["state"] == "draft"


def test_data_dir_is_private(tmp_path, monkeypatch):
    from pricemigrate import store as store_mod
    target = tmp_path / "PriceMigrate"
    monkeypatch.setattr(store_mod.platformdirs, "user_data_dir", lambda *a, **k: str(target))
    assert store_mod.default_db_path() == target / "pricemigrate.db"
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o700
