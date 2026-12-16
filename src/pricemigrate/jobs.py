"""Background jobs: preview, run and verify, one at a time, in a worker thread.

The page polls `Jobs.current` for progress. Stopping sets a flag the executor checks between
subscriptions, so the request in flight always finishes and is recorded first.
"""
from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from typing import Callable

from .core.executor import RESULTS, execute, new_run_id, reload_config
from .core.formatting import now_iso
from .core.planner import build_plan
from .core.rules import Abort
from .core.stripe_io import StripeIO, explain_error
from .core.verifier import verify
from .demo import DemoIO
from .store import RUNNABLE, VERIFIABLE, StateError, Store


class JobBusy(Exception):
    """Another job is already running."""


@dataclass
class Job:
    id: int
    kind: str              # preview | run | verify
    migration_id: int
    limit: int | None = None
    state: str = "running"  # running | done | stopped | failed
    phase: str = ""        # what is happening now, in plain words
    done: int = 0
    total: int | None = None
    counts: dict = field(default_factory=dict)
    error: str | None = None
    run_id: str | None = None
    started_at: str = field(default_factory=now_iso)
    finished_at: str | None = None
    _stop: threading.Event = field(default_factory=threading.Event, repr=False)

    @property
    def running(self) -> bool:
        return self.state == "running"

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def stop(self) -> None:
        self._stop.set()


class Jobs:
    """Starts jobs, at most one at a time. `io_for(connection)` returns a StripeIO for a saved
    connection, reading its key from the Keychain at the start of each job. `on_busy(bool)` is
    told when a job starts and ends (the server uses it to prevent idle sleep)."""

    def __init__(self, store: Store, io_for: Callable[[dict], StripeIO],
                 on_busy: Callable[[bool], None] | None = None):
        self.store = store
        self.io_for = io_for
        self.on_busy = on_busy
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._thread: threading.Thread | None = None
        self.current: Job | None = None  # the running job, or the last one to finish

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout: float | None = None) -> Job | None:
        t = self._thread
        if t is not None:
            t.join(timeout)
        return self.current

    def stop(self) -> None:
        job = self.current
        if job and job.running:
            job.stop()

    # ------------------------------------------------------------------ starting

    def start_preview(self, migration_id: int) -> Job:
        def begin():
            if self.store.has_run(migration_id):
                raise StateError("This migration has already started running, so its preview can't change.")
            return self.store.transition(migration_id, "previewing", ("draft", "previewed"))
        return self._start("preview", migration_id, begin, self._preview)

    def start_run(self, migration_id: int, limit: int | None = None) -> Job:
        if limit is not None and limit < 1:
            raise ValueError("limit must be at least 1")
        begin = lambda: self.store.transition(migration_id, "running", RUNNABLE)
        return self._start("run", migration_id, begin, self._run, limit=limit)

    def start_verify(self, migration_id: int) -> Job:
        def begin():
            m = self.store.get_migration(migration_id)
            if m is None or m["state"] not in VERIFIABLE:
                raise StateError("Only a migration that has run can be checked.")
            return m["state"]
        return self._start("verify", migration_id, begin, self._verify)

    def _start(self, kind: str, migration_id: int, begin: Callable[[], str], work: Callable,
               limit: int | None = None) -> Job:
        with self._lock:
            if self.busy:
                raise JobBusy("Something else is already running. Wait for it to finish, or stop it first.")
            prev_state = begin()  # state change happens before returning, so the page sees it at once
            job = Job(id=next(self._ids), kind=kind, migration_id=migration_id, limit=limit)
            self.current = job
            self._thread = threading.Thread(target=self._main, args=(job, work, prev_state),
                                            name=f"job-{job.id}-{kind}", daemon=True)
            self._thread.start()
            return job

    def _main(self, job: Job, work: Callable, prev_state: str) -> None:
        # Exceptions are caught (and the state restored) here; anything harsher than Exception
        # behaves like a crash, and Store.recover() cleans up on the next start.
        try:
            self._notify(True)  # Windows sleep requests are scoped to this thread.
            work(job, prev_state)
            if job.state == "running":
                job.state = "stopped" if job.stopping else "done"
        except Exception as e:
            job.state = "failed"
            job.error = str(e) if isinstance(e, (Abort, StateError)) else explain_error(e)
            self._on_failure(job, prev_state)
        finally:
            job.finished_at = now_iso()
            self._notify(False)

    def _notify(self, busy: bool) -> None:
        if self.on_busy:
            try:
                self.on_busy(busy)
            except Exception:  # preventing idle sleep is a nicety; never let it break a job
                pass

    def shutdown(self, timeout: float) -> None:
        """Before the app exits: a run stops after the subscription in flight (its result is
        recorded first). Previews and checks are read-only and simply end with the process."""
        job = self.current
        if job is None or not job.running:
            return
        job.stop()
        if job.kind == "run":
            self.wait(timeout)

    def _on_failure(self, job: Job, prev_state: str) -> None:
        m = self.store.get_migration(job.migration_id)
        if m is None:
            return
        if job.kind == "preview" and m["state"] == "previewing":
            self.store.transition(job.migration_id, prev_state, ("previewing",), error=job.error)
        elif job.kind == "run" and m["state"] == "running":
            # Before run_start nothing was written: go back. After it, the run is resumable.
            to = "stopped" if job.run_id else prev_state
            if job.run_id:
                self.store.append_event(job.migration_id, job.run_id, "run_end",
                                        detail={"error": job.error, **job.counts})
            self.store.transition(job.migration_id, to, ("running",), error=job.error)
        else:
            self.store.set_error(job.migration_id, job.error)

    def connection_io(self, conn: dict, migration=None) -> StripeIO | DemoIO:
        """A StripeIO for a saved connection, its key read from the Keychain now and its mode
        cross-checked against the connection's."""
        if conn.get("demo"):
            if conn["livemode"]:
                raise Abort("A demo cannot use a live connection.")
            if migration:
                return DemoIO(migration["created_at"], self.store.plan_rows(migration["id"]))
            return DemoIO()
        io = self.io_for(conn)
        if io.live != conn["livemode"]:
            raise Abort("The saved key's mode (Practice vs Live) doesn't match this connection.")
        return io

    def _io(self, migration: dict) -> StripeIO | DemoIO:
        conn = self.store.get_connection(migration["connection_id"])
        if conn is None:
            raise Abort("The Stripe connection for this migration was removed.")
        return self.connection_io(conn, migration)

    # ------------------------------------------------------------------ work

    def _preview(self, job: Job, prev_state: str) -> None:
        m = self.store.get_migration(job.migration_id)
        io = self._io(m)
        job.phase = "Checking sample subscriptions" if isinstance(io, DemoIO) else "Looking up subscriptions in Stripe"

        def progress(n: int) -> None:
            job.done = n

        result = build_plan(io, m["new_price"]["id"], [p["id"] for p in m["current_prices"]],
                            m["statuses"], on_progress=progress)
        job.counts = result.counts
        self.store.save_preview(job.migration_id, result)

    def _run(self, job: Job, prev_state: str) -> None:
        mid = job.migration_id
        m = self.store.get_migration(mid)
        io = self._io(m)
        job.phase = "Checking the new price"
        current_ids = [p["id"] for p in m["current_prices"]]
        cfg = reload_config(io, m["new_price"], current_ids, m["statuses"])

        pending = self.store.plan_rows(mid, not_updated_only=True)
        rows = pending[: job.limit] if job.limit else pending
        job.total, job.counts = len(rows), dict.fromkeys(RESULTS, 0)
        job.run_id = new_run_id()
        self.store.append_event(mid, job.run_id, "run_start", detail={
            "limit": job.limit, "rows": len(rows), "livemode": io.live, "new_price": cfg.new["id"]})
        job.phase = "Moving subscriptions"

        def on_event(event: dict) -> None:
            self.store.record_row(mid, job.run_id, event)  # committed before the next subscription
            job.counts[event["result"]] += 1
            job.done += 1

        result = execute(io, cfg, rows, job.run_id, on_event=on_event, should_stop=job._stop.is_set)
        complete = not result.stopped and len(rows) == len(pending)
        self.store.append_event(mid, job.run_id, "run_end",
                                detail={**result.counts, "stopped": result.stopped, "complete": complete})
        self.store.transition(mid, "finished" if complete else "stopped", ("running",))
        if result.stopped:
            job.state = "stopped"
        elif complete:
            self._verify(job, "finished")  # verification runs automatically when a run ends

    def _verify(self, job: Job, prev_state: str) -> None:
        mid = job.migration_id
        m = self.store.get_migration(mid)
        io = self._io(m)
        rows = self.store.plan_rows(mid)
        job.phase = "Checking sample results" if isinstance(io, DemoIO) else "Checking the results in Stripe"
        job.done, job.total = 0, len(rows)

        def progress(n: int) -> None:
            job.done = n

        report = verify(io, m["new_price"]["id"], [p["id"] for p in m["current_prices"]], m["statuses"],
                        rows, review_count=len(self.store.review_rows(mid)), on_progress=progress)
        self.store.save_report(mid, report)
        if m["state"] in ("finished", "verified"):
            self.store.transition(mid, "verified", ("finished", "verified"))
        job.phase = "Done"
