"""One migration: preview tables, the trial option, the test batch and the rest of the run
(typed confirmation in live mode), stop/resume, the report and CSV exports (SPEC §4.4-4.6).

The page is a series of steps (prices, preview, test batch, the rest, report) shown one at a
time beside a rail. The migration's state decides which step it opens on; earlier steps can be
re-read, and `?step=` can only reach steps the state allows. Every POST here only *starts* a job
or changes the preview settings; each subscription is still re-checked against Stripe right
before its write, whatever page the form came from.
"""
from __future__ import annotations

from typing import Annotated
from urllib.parse import urlencode

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..jobs import JobBusy, Jobs
from ..store import RUNNABLE, VERIFIABLE, StateError, Store
from . import exports

PAGE_SIZE = 50
STEPS = ("prices", "preview", "batch", "rest", "report")
STEP_TITLES = {"prices": "Prices", "preview": "Preview", "batch": "Test batch", "rest": "Move the rest",
               "report": "Report"}
DEFAULT_BATCH = 5
OUTCOME_ORDER = {"failed": 0, "review": 1, None: 2, "skipped": 3, "updated": 4}
OUTCOME_FILTERS = {"": "Everyone", "pending": "Not moved yet", "updated": "Moved", "failed": "Failed",
                   "review": "Needs review", "skipped": "Already on the new price"}


def _who(r: dict) -> str:
    return (r.get("customer_name") or r.get("customer_email") or r.get("customer_id") or "").lower()


PLAN_SORTS = {
    "customer": lambda r: (_who(r), r["subscription_id"]),
    "amount": lambda r: (r["old_amount"] is None, r["old_amount"] or 0, _who(r)),
    "renewal": lambda r: (r["next_renewal"] or "9999", _who(r)),
    "status": lambda r: (r["status"] or "", _who(r)),
    "result": lambda r: (OUTCOME_ORDER.get(r["outcome"], 2), _who(r)),
}
REVIEW_SORTS = {
    "reason": lambda r: (r["reason_text"], _who(r)),
    "customer": lambda r: (_who(r), r["subscription_id"]),
    "status": lambda r: (r["status"] or "", _who(r)),
}


def _matches(r: dict, q: str) -> bool:
    hay = " ".join(str(r.get(k) or "") for k in ("customer_name", "customer_email", "customer_id", "subscription_id"))
    return all(w in hay.lower() for w in q.lower().split())


def _int(v, default: int = 1) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def table(rows: list[dict], sorts: dict, sort: str, desc: bool, q: str, page: int, keep=lambda r: True) -> dict:
    """Filter, sort and paginate rows for one table."""
    sort = sort if sort in sorts else next(iter(sorts))
    shown = [r for r in rows if keep(r) and (not q or _matches(r, q))]
    shown.sort(key=sorts[sort], reverse=desc)
    pages = max(1, -(-len(shown) // PAGE_SIZE))
    page = min(max(1, page), pages)
    return {"rows": shown[(page - 1) * PAGE_SIZE: page * PAGE_SIZE], "filtered": len(shown), "total": len(rows),
            "page": page, "pages": pages, "sort": sort, "desc": desc, "q": q}


def landing_step(state: str, runs: list[dict], job=None) -> str:
    """The step a migration opens on: the one with the next thing to do (or to read)."""
    if state in ("finished", "verified"):
        return "report"
    if state == "running":
        # Ask the running job: its run_start event is only written after a Stripe call, so right
        # after Move is clicked the last recorded run is still the previous one.
        if job and job.kind == "run" and job.running:
            return "batch" if job.limit else "rest"
        return "batch" if runs and runs[-1].get("limit") else "rest"
    if state == "stopped":
        return "batch" if all(r.get("limit") for r in runs) else "rest"
    return "preview"  # draft, previewing, previewed


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def rail_steps(m: dict, runs: list[dict], landing: str, viewed: str, pending: int, job, report) -> list[dict]:
    """The rail: each step's status (done, current, todo), a one-line result, and whether it opens."""
    state, c = m["state"], m.get("preview_counts") or {}
    here = STEPS.index(landing)
    # The step after the current one opens once its button would (Continue on the step before).
    if (landing == "preview" and state == "previewed" and pending) or \
            (landing == "batch" and state == "stopped" and pending):
        here_open = here + 1
    else:
        here_open = here
    running = bool(job and job.running)
    batches = [r for r in runs if r.get("limit")]
    batch_moved = sum((r.get("end") or {}).get("updated", 0) for r in batches)
    full = [r for r in runs if not r.get("limit")]

    notes = {"prices": _plural(len(m["current_prices"]), "price") + " → 1"}
    if state == "draft":
        notes["preview"] = "Not run yet"
    elif state == "previewing":
        notes["preview"] = "Looking up customers…"
    else:
        notes["preview"] = f"{c.get('to_update', 0)} to move · {c.get('needs_review', 0)} to review"
    if running and landing == "batch":
        notes["batch"] = "Moving…"
    elif batches:
        notes["batch"] = f"{batch_moved} moved" + (", check them" if landing == "batch" else "")
    else:
        notes["batch"] = "Not started"
    if running and landing == "rest":
        notes["rest"] = f"Moving… {job.done} of {job.total}" if job.total else "Moving…"
    elif full and state == "stopped":
        notes["rest"] = f"Paused · {pending} left"
    elif full or (state in ("finished", "verified") and not pending):
        notes["rest"] = "Done" if not pending else f"Done · {pending} not moved"
    else:
        notes["rest"] = f"{pending} waiting" if m.get("preview_counts") else ""
    if report:
        k = report["counts"]
        notes["report"] = (f"{k['not_migrated']} not on the new price" if k.get("not_migrated")
                           else f"All {k['migrated']} on the new price")
    else:
        notes["report"] = ""
    return [{"key": key, "title": STEP_TITLES[key], "note": notes[key], "number": i + 1,
             "status": "done" if i < here else ("current" if i == here else "todo"),
             "open": i <= here_open, "viewed": key == viewed}
            for i, key in enumerate(STEPS)]


def new_steps() -> list[dict]:
    """The rail on the price picker, before the migration exists."""
    return [{"key": key, "title": STEP_TITLES[key], "note": "", "number": i,
             "status": "current" if key == "prices" else "todo", "open": False, "viewed": key == "prices"}
            for i, key in enumerate(STEPS, start=1)]


def add_migration_routes(app: FastAPI, store: Store, jobs: Jobs, render) -> None:

    def load(migration_id: int) -> tuple[dict, dict]:
        m = store.get_migration(migration_id)
        if m is None:
            raise HTTPException(404)
        conn = store.get_connection(m["connection_id"])
        if conn is None:
            raise HTTPException(404)
        return m, conn

    def page(request: Request, m: dict, conn: dict, status_code: int = 200, step: str | None = None, **extra):
        mid = m["id"]
        p = request.query_params
        job = jobs.current if jobs.current and jobs.current.migration_id == mid else None
        busy = bool(job and job.running) or m["state"] in ("previewing", "running")
        plan = store.plan_rows(mid)
        review = store.review_rows(mid)
        pending = [r for r in plan if r["outcome"] != "updated"]
        runs = store.runs(mid)
        last = runs[-1] if runs else None
        last_batch = next((r for r in reversed(runs) if r.get("limit")), None)
        batch_rows = []
        if last_batch:
            by_sid = {r["subscription_id"]: r for r in plan}
            batch_rows = [{**by_sid.get(e["subscription_id"], {}), "result": e["result"],
                           "detail": (e["detail"] or {}).get("detail")}
                          for e in store.events(mid, "row") if e["run_id"] == last_batch["run_id"]]

        outcome = p.get("outcome", "")
        outcome = outcome if outcome in OUTCOME_FILTERS else ""
        plan_table = table(plan, PLAN_SORTS, p.get("sort", "customer"), p.get("dir") == "desc", p.get("q", "").strip(),
                           _int(p.get("page")),
                           keep=lambda r: not outcome or (r["outcome"] or "pending") == outcome)
        reason = p.get("reason", "")
        review_table = table(review, REVIEW_SORTS, p.get("rsort", "reason"), p.get("rdir") == "desc",
                             p.get("rq", "").strip(), _int(p.get("rpage")),
                             keep=lambda r: not reason or r["reason_text"] == reason)
        # Filter by the sentence shown, not the code: one code (status_not_selected) has a
        # sentence per status, e.g. "in a free trial" and "paused".
        reasons = {}
        for r in review:
            reasons.setdefault(r["reason_text"], [r["reason_text"], 0])[1] += 1

        def url(**changes) -> str:
            """This page's URL with some table parameters changed (empty values dropped)."""
            params = {k: v for k, v in p.items()}
            params.update({k: v for k, v in changes.items()})
            return f"/migrations/{mid}?" + urlencode({k: v for k, v in params.items() if v not in ("", None)})

        report = store.get_report(mid) if m["state"] in VERIFIABLE else None
        not_moved = []
        if report:
            by_sid = {r["subscription_id"]: r for r in plan}
            not_moved = [{**by_sid.get(o["subscription_id"], {}), **o} for o in report.get("outcomes", [])
                         if o["result"] != "migrated"]
        only_batches = bool(runs) and all(r.get("limit") for r in runs)
        landing = landing_step(m["state"], runs, job)
        steps = rail_steps(m, runs, landing, "", len(pending), job, report if landing == "report" else None)
        opens = {s["key"] for s in steps if s["open"]}
        wanted = step or p.get("step", "")
        if step:  # chosen by the server (a form error shown where the form was)
            viewed = step
        elif wanted == "activity" and runs:
            viewed = "activity"
        else:
            viewed = wanted if wanted in opens else landing
        for s in steps:
            s["viewed"] = s["key"] == viewed
        tab = p.get("tab", "")
        tab = tab if tab in ("move", "review") else "move"
        return render(
            request, "migration.html", mode=("live" if conn["livemode"] else "test"), status_code=status_code,
            m=m, conn=conn, live=conn["livemode"], this_job=job, busy=busy,
            steps=steps, step=viewed, landing=landing, step_titles=STEP_TITLES, tab=tab,
            checked=extra.pop("checked", p.get("checked") == "yes"),
            plan_table=plan_table, review_table=review_table, outcome=outcome, outcome_filters=OUTCOME_FILTERS,
            reason=reason, reasons=reasons, url=url, counts=store.outcome_counts(mid),
            pending=len(pending), runs=runs, last_run=last, batch_rows=batch_rows, only_batches=only_batches,
            has_run=bool(runs), can_preview=m["state"] in ("draft", "previewed") and not runs,
            can_run=m["state"] in RUNNABLE and bool(pending) and not busy,
            default_batch=min(DEFAULT_BATCH, len(pending)) or 1, report=report, not_moved=not_moved,
            trialing="trialing" in (m["statuses"] or []), **extra)

    @app.get("/migrations/{migration_id}", response_class=HTMLResponse)
    def migration_page(request: Request, migration_id: int):
        m, conn = load(migration_id)
        return page(request, m, conn)

    @app.post("/migrations/{migration_id}/preview")
    def preview(request: Request, migration_id: int):
        load(migration_id)
        jobs.start_preview(migration_id)  # StateError / JobBusy are shown as a plain message
        return RedirectResponse(f"/migrations/{migration_id}", status_code=303)

    @app.post("/migrations/{migration_id}/statuses")
    def set_statuses(request: Request, migration_id: int, trialing: Annotated[str, Form()] = ""):
        """The "also move customers in a free trial" checkbox: saves the choice and re-runs the preview."""
        m, _ = load(migration_id)
        if jobs.busy:
            raise JobBusy("Something else is already running. Wait for it to finish, or stop it first.")
        if m["state"] not in ("draft", "previewed"):
            raise StateError("The trial option can only change before the first run.")
        store.set_statuses(migration_id, ["active", "trialing"] if trialing == "yes" else ["active"])
        jobs.start_preview(migration_id)
        return RedirectResponse(f"/migrations/{migration_id}", status_code=303)

    @app.post("/migrations/{migration_id}/run", response_class=HTMLResponse)
    def run(request: Request, migration_id: int, kind: Annotated[str, Form()] = "",
            batch_size: Annotated[str, Form()] = "", confirm_count: Annotated[str, Form()] = "",
            checked: Annotated[str, Form()] = "", after: Annotated[str, Form()] = ""):
        m, conn = load(migration_id)
        job = jobs.current
        if job and job.running and job.migration_id == migration_id:
            return RedirectResponse(f"/migrations/{migration_id}", status_code=303)  # a resubmit: show progress
        if m["state"] not in RUNNABLE:
            raise StateError("This price change can't run now. Preview it first.")
        pending = len(store.plan_rows(migration_id, not_updated_only=True))
        if pending == 0:
            raise StateError("Every customer in the preview has already been moved.")
        runs = store.runs(migration_id)

        where = "in the demo" if conn["demo"] else "in Stripe"

        def again(error: str):
            # Show the error on the step the form was on.
            return page(request, m, conn, status_code=400, run_error=error, checked=checked == "yes",
                        step="batch" if kind == "batch" or not runs else
                        ("report" if m["state"] in ("finished", "verified") else "rest"))

        if _int(after, -1) != len(runs):
            # Double click, browser re-send or an old tab: never start a second run from the same form.
            return again("This page was out of date, so nothing was started. Check the page below and try again.")
        if kind == "batch":
            size = _int(batch_size, 0)
            if size < 1:
                return again("Enter how many customers to put in the test batch (at least 1).")
            limit = min(size, pending)
        elif kind == "rest":
            if not runs:
                return again(f"Start with a test batch, then check those customers {where} before moving the rest.")
            if all(r.get("limit") for r in runs) and checked != "yes":
                return again(f"Tick the box to confirm you've checked the test batch customers {where}.")
            limit = None
        else:
            raise HTTPException(400, "Unknown kind of run.")
        n = limit or pending
        if conn["livemode"] and confirm_count.strip() != str(n):
            return again(f"To confirm, type the number of customers to move: {n}.")
        jobs.start_run(migration_id, limit)
        return RedirectResponse(f"/migrations/{migration_id}", status_code=303)

    @app.post("/migrations/{migration_id}/verify")
    def verify(request: Request, migration_id: int):
        load(migration_id)
        jobs.start_verify(migration_id)
        return RedirectResponse(f"/migrations/{migration_id}", status_code=303)

    # ------------------------------------------------------------------ CSV

    @app.get("/migrations/{migration_id}/customers.csv")
    def plan_export(migration_id: int):
        m, conn = load(migration_id)
        return exports.plan_csv(m, store.plan_rows(migration_id), None if conn["demo"] else conn["livemode"])

    @app.get("/migrations/{migration_id}/review.csv")
    def review_export(migration_id: int):
        m, conn = load(migration_id)
        return exports.review_csv(m, store.review_rows(migration_id), None if conn["demo"] else conn["livemode"])

    @app.get("/migrations/{migration_id}/report.csv")
    def report_export(migration_id: int):
        m, conn = load(migration_id)
        report = store.get_report(migration_id)
        if report is None:
            raise HTTPException(404, "There is no report yet. It is made when a run finishes, or with Check again.")
        return exports.report_csv(m, report, store.plan_rows(migration_id), None if conn["demo"] else conn["livemode"])
