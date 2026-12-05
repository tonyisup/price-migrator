# Price Migrator (local web app)

Read `SPEC.md` before doing anything: it is the kickoff spec, including the exact migration rules
and the localhost security requirements.

- Reference behaviour: `../scripts/bulk_price_update.py` and `../scripts/tests/` (the command-line
  script, a separate git repo checked out next to this one). Copy the logic into
  `src/pricemigrate/core/`; only edit `../scripts/` when asked, and keep its fixes in step with
  `core/`.
- Safety over speed: anything ambiguous goes to the review list and is never changed. Stripe is
  the truth; re-check before every write; local state never decides whether to write.
- Python via uv: `uv run pytest`. No Node, no CDN assets.
- The server binds to 127.0.0.1 only and requires the per-launch token, Host and Origin checks
  (SPEC §9). Don't weaken these for convenience during development.
- Never commit or print API keys, `.env`, the SQLite database, or exported customer data.

## Progress
(Append one line per finished milestone from SPEC.md §12.)
- M1 Core (2026-12-03): uv project (stripe==17.1.0, API 2026-11-18.endive), `core/` stripe_io, rules, planner, executor, verifier, formatting; tests 1, 2, 5 ported (30 passing).
- M2 Store + jobs (2026-12-04): SQLite store (WAL, 0600 file/0700 dir, versioned schema, append-only events via triggers, crash recovery), one-at-a-time job runner (preview, run with test batch/stop/resume, auto-verify); test 3 (47 passing).
- M3 Web shell + security (2026-12-04): FastAPI app on a self-bound 127.0.0.1 socket, per-launch token -> HttpOnly SameSite=Strict cookie, Host/Sec-Fetch-Site/Origin checks in ASGI middleware, app-wide CSRF dependency, CSP, vendored htmx 2.0.11 (npm integrity checked), layout + mode banner + job progress fragment, server.json 0600; test 4 (79 passing).
- M4 Connect + choose prices (2026-12-04): restricted-key-only connect (format check, 4 permission probes, optional account name, duplicate/mode checks), key in Keychain under the connection id, replace key / remove; price picker grouped by product (archived prices selectable as current), live blocking checks via htmx, re-checked in Stripe on submit, creates the migration and starts the preview; tests block real network (132 passing).
- M5 Preview, run, report (2026-12-04): migration page driven by state; preview summary + sortable/filterable/paged plan and review tables (htmx swaps one table), trial checkbox re-previews; test batch first (configurable), batch results with Show in Stripe, "checked them" tick before the rest, typed count in live, stale/double-submit guard, stop/resume/retry, report + Check again, activity log; CSV exports (BOM, formula-safe cells); 159 passed.
- M6 Launcher + install (2026-12-04): `pricemigrate` CLI (open/quit/status/install-shortcut/update, `python -m pricemigrate`), detached isolated background server with server.log 0600, single instance via flock + launch lock, auth-token probe to find a live server, Quit button (confirms during a run), graceful stop of a run on any exit, 2 h idle exit, caffeinate while a job runs, osacompile shortcut (+ optional Dock), wheel install verified with uv tool in scratch; docs/INSTALL.md with test 7 checklist (manual, clean account still to do); 185 passed.
- M7 Sandbox acceptance (2026-12-04): `sandbox/seed.py` (seed/cleanup/snapshot/check/status, trial endings, auto tax), two full browser passes on a Stripe sandbox (255 moved, 11 reviewed, test batch, stop/resume, report, 3 CSVs, no invoices or prorations from the app); fixed: Stripe resets quantity to 1 on a price change (now sent and checked, in the app and in ../scripts/bulk_price_update.py), Referrer-Policy blocked every form, copy and layout fixes; docs/ACCEPTANCE.md, docs/CLIENT-GUIDE.md (now USER-GUIDE.md) with screenshots; 191 passing.
