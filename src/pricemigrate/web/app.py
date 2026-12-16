"""The FastAPI app: server-rendered pages and htmx fragments."""
from __future__ import annotations

import logging
from pathlib import Path

from typing import Annotated

import stripe
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..core.formatting import format_amount, format_price, status_label
from ..core.rules import Abort, tax_label
from ..core.stripe_io import explain_error, redact
from ..jobs import JobBusy, Jobs
from ..secrets import STORE_NAME
from ..store import StateError, Store
from .exports import OUTCOME_LABELS, VERIFY_LABELS, dashboard_url
from .migration_routes import add_migration_routes
from .security import CSRF_FIELD, Security, SecurityMiddleware, csrf_protect
from .setup_routes import add_setup_routes

HERE = Path(__file__).parent
log = logging.getLogger("pricemigrate")

STATE_LABELS = {
    "draft": "Not previewed yet",
    "previewing": "Preview in progress",
    "previewed": "Previewed, not started",
    "running": "Running",
    "stopped": "Paused — you can resume",
    "finished": "Finished",
    "verified": "Finished and checked",
}


def create_app(store: Store, jobs: Jobs, security: Security, keys=None) -> FastAPI:
    """`keys` stores API keys (default: the OS credential store via pricemigrate.secrets)."""
    if keys is None:
        from .. import secrets as keys
    app = FastAPI(dependencies=[Depends(csrf_protect)], docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.jobs, app.state.security = store, jobs, security
    app.state.request_shutdown = None  # set by server.serve(); stops the server after this response
    app.add_middleware(SecurityMiddleware, security=security)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["credential_store"] = STORE_NAME
    templates.env.filters.update(money=lambda v, cur: format_amount(v, cur), price=format_price,
                                 status=status_label, state=lambda s: STATE_LABELS.get(s, s),
                                 outcome=lambda o: OUTCOME_LABELS.get(o, o), verified=lambda v: VERIFY_LABELS.get(v, v),
                                 dashboard=dashboard_url, tax=tax_label)

    def mode_of(connection_id: int | None) -> str | None:
        conn = store.get_connection(connection_id) if connection_id else None
        if conn and conn["demo"]:
            return "demo"
        return None if conn is None else ("live" if conn["livemode"] else "test")

    def job_context() -> dict:
        job = jobs.current
        if job is None:
            return {"job": None, "job_migration": None}
        return {"job": job, "job_migration": store.get_migration(job.migration_id)}

    def render(request: Request, name: str, mode: str | None = None, status_code: int = 200, **ctx):
        jc = job_context()
        if ctx.get("conn", {}).get("demo"):
            mode = "demo"
        if mode is None and name in ("home.html", "_job.html", "quit.html") and jc["job"] is not None and jc["job"].running:
            mode = mode_of(jc["job_migration"]["connection_id"])  # a running job sets the banner
        return templates.TemplateResponse(request, name, {
            "demo": mode == "demo", "mode": mode, "csrf_token": security.csrf, "csrf_field": CSRF_FIELD, **jc, **ctx},
            status_code=status_code)

    app.state.render = render

    # ------------------------------------------------------------------ errors

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        return render(request, "error.html", status_code=exc.status_code,
                      message=exc.detail if exc.status_code != 404 else "That page doesn't exist.")

    @app.exception_handler(StateError)
    @app.exception_handler(JobBusy)
    @app.exception_handler(Abort)
    async def user_error(request: Request, exc: Exception):
        return render(request, "error.html", status_code=409, message=str(exc))

    @app.exception_handler(stripe.StripeError)
    async def stripe_error(request: Request, exc: stripe.StripeError):
        return render(request, "error.html", status_code=502, message=explain_error(exc))

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        log.error("Unexpected error on %s: %s", request.url.path, redact(f"{type(exc).__name__}: {exc}"))
        return render(request, "error.html", status_code=500,
                      message="Something went wrong. Nothing was changed in Stripe by this page.")

    # ------------------------------------------------------------------ pages

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        connections = {c["id"]: c for c in store.list_connections()}
        migrations, demos = [], []
        for m in store.list_migrations():
            m["connection"] = connections.get(m["connection_id"])
            m["outcomes"] = store.outcome_counts(m["id"])
            m["checked"] = store.report_counts(m["id"]) if m["state"] == "verified" else None
            if m["connection"] and m["connection"]["demo"]:
                demos.append(m)
            else:
                migrations.append(m)
        return render(request, "home.html", connections=[c for c in connections.values() if not c["demo"]],
                      migrations=migrations, demos=demos)

    @app.post("/demo")
    def start_demo():
        return RedirectResponse(f"/connections/{store.demo_connection()}/new", status_code=303)

    @app.get("/jobs/current", response_class=HTMLResponse)
    def job_fragment(request: Request, migration_id: int | None = None):
        # A tab left open on a demo must never pick up another migration's Stop button.
        if migration_id is not None and (not jobs.current or jobs.current.migration_id != migration_id):
            return HTMLResponse("", headers={"HX-Refresh": "true"})
        response = render(request, "_job.html")
        if request.headers.get("hx-request") and not (jobs.current and jobs.current.running):
            response.headers["HX-Refresh"] = "true"  # the job just ended: reload to show its results
        return response

    @app.post("/jobs/stop")
    def stop_job(request: Request, migration_id: int | None = None):
        job = jobs.current
        if job and job.running:
            if job.migration_id != migration_id:
                return HTMLResponse("This job has changed. Reload the page.", status_code=409,
                                    headers={"HX-Refresh": "true"})
            job.stop()
        if request.headers.get("hx-request"):
            return render(request, "_job.html")
        return RedirectResponse("/", status_code=303)

    add_setup_routes(app, store, jobs, keys, render)
    add_migration_routes(app, store, jobs, render)

    @app.post("/quit", response_class=HTMLResponse)
    def quit_app(request: Request, confirm: Annotated[str, Form()] = ""):
        job = jobs.current
        run_active = bool(job and job.running and job.kind == "run")
        if run_active and confirm != "yes":
            return render(request, "quit.html", confirm_needed=True, bye=False)
        if app.state.request_shutdown:
            app.state.request_shutdown()
        return render(request, "quit.html", confirm_needed=False, stopping_run=run_active, bye=True)

    @app.get("/favicon.ico")
    def favicon():
        return Response(status_code=204)

    return app

