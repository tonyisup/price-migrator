"""Connect a Stripe account, manage it, and choose prices (SPEC §4.2-4.3).

The pasted key goes from the form to the Keychain and is never rendered, logged or stored in
SQLite. Price choices are re-read from Stripe on submit; the list on the page is only a menu.
"""
from __future__ import annotations

import re
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..core.catalog import ChoiceCheck, fetch_choice, group_by_product, load_prices, snapshot
from ..core.keys import KeyCheck, KeyProblem, check_key, clean_key, format_problem
from ..core.rules import Abort
from ..core.stripe_io import StripeIO
from .. import demo
from ..jobs import JobBusy, Jobs
from ..store import Store
from .migration_routes import new_steps

_PRICE_ID = re.compile(r"[A-Za-z0-9_.:\-]{1,255}")
MAX_LABEL = 60


def clean_label(raw: str) -> str:
    return " ".join((raw or "").split())[:MAX_LABEL]


def validate_key(raw: str, *, allow_test_secret: bool = False) -> tuple[str, KeyCheck]:
    """Format check, then read calls against Stripe. Raises KeyProblem."""
    key = clean_key(raw)
    problem = format_problem(key, allow_test_secret=allow_test_secret)
    if problem:
        raise KeyProblem(problem)
    return key, check_key(StripeIO(key))


def mode(conn: dict) -> str:
    return "live" if conn["livemode"] else "test"


def add_setup_routes(app: FastAPI, store: Store, jobs: Jobs, keys, render) -> None:

    def connection_or_404(connection_id: int) -> dict:
        conn = store.get_connection(connection_id)
        if conn is None:
            raise HTTPException(404)
        return conn

    # ------------------------------------------------------------------ connect

    @app.get("/connect", response_class=HTMLResponse)
    def connect_page(request: Request):
        return render(request, "connect.html")

    @app.post("/connect", response_class=HTMLResponse)
    def connect_submit(request: Request, api_key: Annotated[str, Form()] = "", label: Annotated[str, Form()] = "",
                       sandbox_consent: Annotated[str, Form()] = ""):
        label = clean_label(label)
        try:
            key, chk = validate_key(api_key, allow_test_secret=sandbox_consent == "yes")
        except KeyProblem as e:
            return render(request, "connect.html", status_code=400, error=str(e), label=label)
        existing = store.find_connection(chk.account_id, chk.live) if chk.account_id else None
        if existing:
            return render(request, "connect.html", status_code=400, label=label, error=(
                f"This Stripe account is already connected as “{existing['label']}”. To use a new key for it, "
                "open it from the Home page and choose Replace key."))
        cid = store.add_connection(label or chk.account_name or ("Live account" if chk.live else "Practice account"),
                                   chk.live, stripe_account_id=chk.account_id, account_name=chk.account_name)
        try:
            keys.set_key(store.get_connection(cid)["keychain_account"], key)
        except Abort as e:
            store.delete_connection(cid)
            return render(request, "connect.html", status_code=500, error=str(e), label=label)
        return RedirectResponse(f"/connections/{cid}?connected=1", status_code=303)

    # ------------------------------------------------------------------ manage

    @app.get("/connections/{connection_id}", response_class=HTMLResponse)
    def connection_page(request: Request, connection_id: int, connected: int = 0):
        conn = connection_or_404(connection_id)
        if conn["demo"]:
            return RedirectResponse("/#demo", status_code=303)
        return render(request, "connection.html", mode=mode(conn), conn=conn, connected=bool(connected),
                      in_use=store.connection_in_use(connection_id))

    @app.post("/connections/{connection_id}/key", response_class=HTMLResponse)
    def replace_key(request: Request, connection_id: int, api_key: Annotated[str, Form()] = "",
                    sandbox_consent: Annotated[str, Form()] = ""):
        conn = connection_or_404(connection_id)

        if conn["demo"]:
            raise HTTPException(404)

        def again(error: str, status: int = 400):
            return render(request, "connection.html", mode=mode(conn), status_code=status, conn=conn,
                          in_use=store.connection_in_use(connection_id), key_error=error)
        try:
            key, chk = validate_key(api_key, allow_test_secret=not conn["livemode"] and sandbox_consent == "yes")
        except KeyProblem as e:
            return again(str(e))
        if chk.live != conn["livemode"]:
            return again(f"This is a {'Live' if chk.live else 'Practice'} key, but this account is "
                         f"{'Live' if conn['livemode'] else 'Practice'}. Connect it as a separate account instead.")
        if conn["stripe_account_id"] and chk.account_id and chk.account_id != conn["stripe_account_id"]:
            return again("This key belongs to a different Stripe account. Connect it as a separate account instead.")
        try:
            keys.set_key(conn["keychain_account"], key)
        except Abort as e:
            return again(str(e), 500)
        updates = {k: v for k, v in (("stripe_account_id", chk.account_id), ("account_name", chk.account_name)) if v}
        if updates:
            store.update_connection(connection_id, **updates)
        return RedirectResponse(f"/connections/{connection_id}?connected=1", status_code=303)

    @app.post("/connections/{connection_id}/remove")
    def remove_connection(request: Request, connection_id: int):
        conn = connection_or_404(connection_id)
        if conn["demo"]:
            raise HTTPException(404)
        store.delete_connection(connection_id)  # refuses (StateError) if the history refers to it
        keys.delete_key(conn["keychain_account"])
        return RedirectResponse("/", status_code=303)

    # ------------------------------------------------------------------ choose prices

    def picker(request: Request, conn: dict, io: StripeIO, chk: ChoiceCheck | None = None,
               current: list[str] = (), new: str | None = None, status_code: int = 200):
        entries = load_prices(io)
        if conn["demo"]:
            usable_new = [e for e in entries if e["id"] == demo.NEW]
            entries = [e for e in entries if e["id"] == demo.CURRENT]
        else:
            usable_new = [e for e in entries if e["active"] and e["product_active"] is not False]
        return render(request, "picker.html", mode=mode(conn), status_code=status_code, conn=conn,
                      current_groups=group_by_product(entries), new_groups=group_by_product(usable_new),
                      selected_current=set(current), selected_new=new, chk=chk, missing=_missing(current, new),
                      steps=new_steps())

    @app.get("/connections/{connection_id}/new", response_class=HTMLResponse)
    def choose_prices(request: Request, connection_id: int):
        conn = connection_or_404(connection_id)
        io = jobs.connection_io(conn)
        if conn["demo"]:
            return picker(request, conn, io, fetch_choice(io, [demo.CURRENT], demo.NEW), [demo.CURRENT], demo.NEW)
        return picker(request, conn, io)

    @app.get("/connections/{connection_id}/check", response_class=HTMLResponse)
    def check_prices(request: Request, connection_id: int, current: Annotated[list[str], Query()] = [],
                     new: str | None = None):
        conn = connection_or_404(connection_id)
        current, new = _ids(current), (_ids([new]) or [None])[0]
        chk = None
        if current and new:
            chk = fetch_choice(jobs.connection_io(conn), current, new)
        return render(request, "_choice.html", mode=mode(conn), conn=conn, chk=chk, missing=_missing(current, new))

    @app.post("/connections/{connection_id}/migrations")
    def create_migration(request: Request, connection_id: int, current: Annotated[list[str], Form()] = [],
                         new: Annotated[str | None, Form()] = None):
        conn = connection_or_404(connection_id)
        io = jobs.connection_io(conn)
        current, new = _ids(current), (_ids([new]) or [None])[0]
        chk = fetch_choice(io, current, new)
        if conn["demo"] and (current != [demo.CURRENT] or new != demo.NEW):
            chk.blockers.append("For this demo, select $10 as the current price and $15 as the new price.")
        if not chk.ok:
            return picker(request, conn, io, chk, current, new, status_code=400)
        mid = store.create_migration(connection_id, snapshot(chk.new), [snapshot(p) for p in chk.current], ["active"])
        try:
            jobs.start_preview(mid)
        except JobBusy:
            pass  # the migration page offers Preview once the other job is done
        return RedirectResponse(f"/migrations/{mid}", status_code=303)


def _ids(values) -> list[str]:
    """Price ids from the form, de-duplicated; anything that can't be a Stripe id is dropped."""
    return list(dict.fromkeys(v for v in values if v and _PRICE_ID.fullmatch(v)))


def _missing(current, new) -> list[str]:
    out = []
    if not current:
        out.append("the price customers are on now")
    if not new:
        out.append("the price to move them to")
    return out
