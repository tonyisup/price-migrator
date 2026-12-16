# Price Migrator — local web app

This is the design spec the app was built from: read it fully before changing code.

## 1. Why this exists

A business owner who runs on Stripe Billing, and isn't technical, needs to move existing
subscriptions from one Stripe Price to another, e.g. a price increase, and wants to do it again in
the future **without a developer**. A reviewed and tested Python script,
`../scripts/bulk_price_update.py`, does that work but needs a terminal. This app puts the same
logic behind a guided, hard-to-misuse page that runs on the user's own computer and opens in their
browser.

**Why a local web app and not a native app:** it reuses the tested Python logic instead of
rewriting it, server-rendered HTML tables are the right tool for "review 300 rows", and it needs no
paid Apple Developer account (§10).

**Principles, in priority order**

1. **Never charge or re-bill a customer unexpectedly.** When in doubt, a subscription goes to the
   "needs review" list and is not touched.
2. **Nothing changes in Stripe without the user seeing exactly what will change and confirming.**
3. **Stripe is the truth, the local database is a record.** Every write is preceded by a fresh
   re-check against Stripe. Local state is never trusted to decide whether to write.
4. **Plain language.** The user does not know what a Price ID, proration or a subscription item
   is. Show product names, amounts and customer names; keep IDs in a details row.
5. **Recoverable.** Stopping, quitting, a dropped connection or a crash mid-run must be safe to
   resume, and doing a step twice must never apply a change twice.

## 2. Source of truth

| What | Where |
|---|---|
| Migration rules, execution and verification | `../scripts/bulk_price_update.py` (`classify`, `incompatibility`, `scan`, `execute`, `verify`) |
| Reference scenarios | `../scripts/tests/test_bulk.py` |
| Wire-format check (form encoding, Idempotency-Key) | `../scripts/tests/test_http.py` |
| Stripe API version the logic was tested against | `2026-11-18.endive` (stripe-python 17.1.0) |

`../scripts/` is the command-line script's own repo, checked out next to this one. **Copy** the
logic into this project's package (§5) instead of importing across folders, then refactor it there.
Run the reference tests with `pip install stripe`, then `python tests/test_bulk.py` and
`python tests/test_http.py` from `../scripts/`. If this app and the script disagree, the script's
behaviour wins unless this spec says otherwise (§6 "differences").

## 3. Scope

**v0.3.0 additions**
- A local demo runs the same workflow for 250 sample customers. An internal credential-free
  connection uses a separate adapter. Each demo reconstructs its own simulated subscriptions
  from its saved outcomes. Real migrations always re-read Stripe.
- A full sandbox key needs explicit consent on creation and replacement. Full live keys stay blocked.

**v1**
- Connect Stripe accounts with restricted API keys stored in Windows Credential Manager or macOS Keychain; clearly separate
  **Practice (test mode)** and **Live** connections.
- Pick the current price(s) and the new price from lists fetched from Stripe.
- Preview (dry run): who will move, who needs review and why; CSV export.
- Run: a small test batch, then the rest, with live progress, stop and resume.
- Verify and final report, CSV export.
- History of past migrations.
- One-paste install, a double-clickable launcher, a Quit button (§10).

**Optional, after v1 is solid** (see §15)
- Create the new price in the app (same product, currency and interval as the current price, new amount).
- "Preview next invoice" for a single customer on demand, using
  `POST /v1/invoices/create_preview` (not for every row: one API call each). Check the current
  parameters in Stripe's docs; `GET /v1/invoices/upcoming` is the retired predecessor.

**Out of scope**: quantity, coupon or interval changes; anything that charges now
(`proration_behavior` other than `none`); Subscription Schedules (never create one, not even to
preview: it is a write and it overrides price changes); Stripe Connect platforms; remote or
multi-user access; running two migrations at once.

## 4. Pages and flow

Server-rendered pages. Every page has a persistent mode banner:
**green "Practice mode — no real customers"** for test keys, **red "LIVE — real customers"** for live keys.

1. **Home.** Saved connections and the migration history (status, date, counts). An unfinished run
   is flagged with a **Resume** button.
2. **Connect.** Paste a restricted key, with a short guide and a link to the Stripe Dashboard page
   for creating one listing the exact permissions (§8). The app validates the key with a cheap read
   call, shows the Stripe account name if the key can read it, and stores the key in the OS credential store.
3. **Choose prices.** "Which price are customers on now?": a searchable list grouped by product,
   e.g. *Pro plan — $10.00 / month*; several allowed. "What should they move to?": pick one.
   Incompatible choices (different currency or interval, free → paid) are blocked here with an
   explanation; a different `tax_behavior` shows a warning.
4. **Preview.** The dry run runs as a background job with a progress bar (it can take minutes).
   Then:
   - Summary: *"312 customers will move from $10.00 to $15.00 / month at their next renewal.
     14 need your review. 3 are already on the new price."*
   - Who will move: customer name/email, current → new amount, next renewal date. Sortable, filterable.
   - Needs review: a plain-language sentence per row (one per rule in §6) and a "Show in Stripe" link.
   - "Also move customers in a free trial" checkbox (off by default; re-runs the preview).
   - In words: *"Nobody is charged today. Each customer keeps paying their current price until
     their next renewal date, then pays the new price."*
   - CSV export.
5. **Run.** First a **test batch of 5** (configurable): confirm, migrate 5, show them with "Show in
   Stripe" links, ask the user to check them before continuing. Then the rest. In live mode the
   confirmation requires typing the number of customers ("Type 312 to confirm"). During the run:
   progress bar, live counts (moved / skipped / needs review / failed), a Stop button (finishes
   the in-flight request, then stops). Closing the browser tab does not stop the run.
6. **Report.** Verification runs automatically when the run ends (and on demand): final counts,
   anything not moved and why, CSV export.

## 5. Architecture

Python 3.12+, managed with **uv** (`pyproject.toml`, `uv.lock`). Dependencies: `stripe`,
`fastapi`, `uvicorn`, `jinja2`, `keyring`, `platformdirs`; dev: `pytest`, `httpx`. No Node, no
build step, no JS framework: server-rendered Jinja templates plus **htmx, vendored as a static
file** (no CDN: works offline, no third-party scripts on a page that can move money).

```
web/
  SPEC.md  CLAUDE.md  pyproject.toml  uv.lock
  src/pricemigrate/
    core/            logic copied from ../scripts/bulk_price_update.py, refactored:
      stripe_io.py     plain(), with_retry(), iter_list(), all_items(); sets api_key/api_version per call
      rules.py         price_snapshot(), incompatibility(), classify(): pure functions
      planner.py       scan + classify -> plan rows / review rows (yields progress)
      executor.py      applies plan rows one by one, emits events, honours a stop flag
      verifier.py      verification + report
    store.py         SQLite (stdlib sqlite3, no ORM), schema in §7
    secrets.py       OS credentials via keyring
    jobs.py          one background worker thread; at most one job at a time
    web/
      app.py           FastAPI app, routes
      security.py      token, Host/Origin checks (§9)
      templates/       Jinja pages and htmx fragments
      static/          htmx.min.js, app.css
    launcher.py      `pricemigrate` CLI: open, quit, install-shortcut (§10)
  tests/
```

- **Core has no web or database imports.** The planner and executor take callbacks (or yield
  events); the job layer persists them. The CLI-shaped parts of the script (`argparse`, `print`,
  `input`, file writing) are not copied.
- **Stripe SDK usage:** the sync stripe-python SDK in a worker thread. Pass the key per request
  (`api_key=` request option), never through the `stripe.api_key` global, because connections can
  differ. Pin `stripe.api_version` to the version in §2.
- **Jobs:** preview, run and verify execute in one worker thread. The page polls a progress
  fragment every second with htmx (simpler than SSE and enough here). Stop sets a flag that the
  executor checks between subscriptions, never mid-request.
- Sequential Stripe calls (one subscription at a time). Thousands of subscriptions take tens of
  minutes, which is acceptable.

## 6. Migration rules (port exactly)

**Pre-flight on the new price** (abort with a clear message if any fails): `active`, `type ==
"recurring"`, `livemode` matches the key. At least one current price is required (the app never
uses the script's "no `--old-price`" mode).

**Scan:** for each status in `active, trialing, past_due, unpaid, paused` and each chosen current
price, `GET /v1/subscriptions?status=…&price=…&expand[]=data.customer`, fully paginated,
de-duplicated by ID. If a subscription's embedded `items.has_more` is true, fetch all its items
with `GET /v1/subscription_items?subscription=…` before classifying.

**classify(subscription, items, config)**: the first matching rule wins.

| # | Condition | Result | Reason |
|---|---|---|---|
| 1 | status not selected (default `active`; plus `trialing` if the checkbox is on) | review | status not selected |
| 2 | an item on the new price and none on a current price | skip | already on new price |
| 3 | an item on the new price and one on a current price | review | both prices present |
| 4 | no item on a current price | review | no item on the current price |
| 5 | more than one item on the current price(s) | review | ambiguous which item |
| 6 | `schedule` set | review | a subscription schedule would overwrite the change |
| 7 | `pending_update` set | review | pending update awaiting payment |
| 8 | item currency ≠ new currency | review | currency differs |
| 9 | `recurring.interval` or `interval_count` differs | review | Stripe would reset billing and invoice immediately |
| 10 | `recurring.usage_type` differs | review | usage type differs |
| 11 | current `unit_amount == 0`, new `!= 0` | review | free → paid: Stripe would invoice immediately |
| 12 | product differs **and** any discount on the subscription (`discounts`, legacy `discount`) or item (`discounts`) | review | coupon may stop applying |
| 13 | `automatic_tax.enabled` and new `tax_behavior` null/`unspecified` | review | Stripe would reject or mis-tax |
| — | otherwise | **update** that item | |

Rules 9 and 11 matter most: Stripe invoices immediately on an interval change or a free → paid
move **even with `proration_behavior=none`**.

**Execute**, per plan row: retrieve the subscription fresh; run `classify` again with the same
config; skip → record skipped; review → record "changed since preview: <reason>"; update but the
item ID or its price differs from the plan → review. Otherwise:

```
POST /v1/subscriptions/{id}
  items[0][id]={item id}   items[0][price]={new price id}   proration_behavior=none
  Idempotency-Key: price-migrate:{runId}:{subscriptionId}:{itemId}
```

No quantity (Stripe keeps it). The response's item must now be on the new price, else failed.
`runId` is new per run (a re-run after a fix must not get Stripe's cached error); retries inside a
run reuse the key. Retries: up to 6 attempts, backoff `min(2^n, 30)s + 0–1s` jitter, on rate limit,
connection and 5xx errors only. A POST that exhausts retries on a connection error is recorded
"failed, outcome unknown; running again is safe".

**Verify**, per plan row: status no longer live → ended since preview; item missing or not on the
new price → not migrated; quantity ≠ planned → not migrated; else migrated. Sweep: subscriptions
in the selected statuses still on a current price (should match the review list), and the total
count on the new price.

**Differences from the script (intentional):** current price(s) always required; trialing is a
checkbox; the confirmation is a typed count; migrations live in the database, not in files.

## 7. Storage

SQLite at `<data dir>/pricemigrate.db` (`platformdirs.user_data_dir("PriceMigrate")`, i.e.
`~/Library/Application Support/PriceMigrate`), directory mode `0700` on macOS, or the user profile ACL under `%LOCALAPPDATA%\PriceMigrate` on Windows, WAL mode, foreign keys on.

| Table | Columns (main) |
|---|---|
| `connections` | id, label, stripe_account_id, account_name, livemode, keychain_account, created_at (**never the key**) |
| `migrations` | id, connection_id, new_price (JSON snapshot), current_prices (JSON snapshots), statuses, state, created_at, updated_at |
| `plan_rows` | migration_id, subscription_id, customer_id, customer_name, customer_email, item_id, old_price_id, quantity, old_amount, new_amount, currency, next_renewal, cancel_at_period_end, outcome, outcome_detail, updated_at |
| `review_rows` | migration_id, subscription_id, customer_id, customer_name, status, reason_code, reason_text |
| `events` | id, migration_id, run_id, ts, subscription_id, kind, result, detail (JSON). **Append-only**: the audit log |
| `reports` | migration_id, generated_at, counts (JSON), details (JSON) |

- Write each event and row outcome in its own committed transaction **after** the Stripe call
  returns, before moving to the next subscription.
- `plan_rows.outcome` is only for display and resume ordering. Resume re-runs the executor over
  every row that isn't `updated`; each row is re-checked against Stripe anyway.
- Migration states: `draft → previewing → previewed → running → stopped | finished → verified`.
  A previewed migration can be re-previewed until its first run starts. On startup, any migration
  left in `previewing` or `running` (crash, power loss) becomes `stopped` with a Resume button.
- Exports (CSV) are written only where the user chooses (browser download).

## 8. Stripe details

- **Restricted key** required for live use and recommended for sandbox use. Permissions to request (check the exact
  names in the Dashboard before writing the in-app guide): Subscriptions write, Prices read (write
  if the create-price option is built), Products read, Customers read. Invoices read only if the
  next-invoice preview is built (check what `create_preview` needs).
- Live vs test: key prefix `sk_live_`/`rk_live_` vs `sk_test_`/`rk_test_`, cross-checked with
  `livemode` on returned objects.
- Calls: `GET /v1/prices?active=true&type=recurring&expand[]=data.product` (picker),
  `GET /v1/prices/{id}`, `GET /v1/subscriptions` (scan, sweep), `GET /v1/subscriptions/{id}`,
  `GET /v1/subscription_items`, `POST /v1/subscriptions/{id}`, `GET /v1/account` (account name,
  if the key allows; verify).
- Pagination with `starting_after`; never the Search API (eventually consistent).
- Amounts are in minor units: format with the currency's decimals (zero-decimal currencies such
  as JPY and KRW have none); `unit_amount` null means tiered pricing ("tiered pricing").
- Map common errors to plain language (401 bad key, 403 missing permission, 429 busy, retrying).

## 9. Local server security

A server on localhost can be reached by JavaScript from any website the user visits, and a
malicious page could otherwise send a request that starts a migration. Required:

- Bind to **127.0.0.1** only, on a random free port. Never `0.0.0.0`.
- **Per-launch secret token.** The launcher opens `http://127.0.0.1:<port>/auth?token=<random>`.
  The server checks it in constant time, sets an `HttpOnly; SameSite=Strict` session cookie and
  redirects to `/`. Every other request needs the cookie.
- **Reject any request whose `Host` header isn't `127.0.0.1:<port>` or `localhost:<port>`** (stops
  DNS rebinding).
- **State-changing requests are POST only**, need an `Origin` header matching the server, and a
  CSRF token in the form or htmx header.
- No CORS headers. `Content-Security-Policy: default-src 'self'`. No third-party resources.
- The launcher token, CSRF value, port and PID go in `<data dir>/server.json` (user profile ACL on Windows, mode `0600` on macOS) so the launcher can reopen
  a running instance.
- The API key is read from the OS credential store per job and never rendered into a page, logged, or stored
  in SQLite.

## 10. Install, launch, quit (Windows and Mac)

Goal: no Apple Developer account, no Gatekeeper prompts, nothing for the user to configure.

- **Install** (done once, possibly with someone helping on a call): one paste into Terminal that installs
  [uv](https://docs.astral.sh/uv/) and then the app, e.g.
  `curl -LsSf https://astral.sh/uv/install.sh | sh && ~/.local/bin/uv tool install <wheel or git URL>
  && ~/.local/bin/pricemigrate install-shortcut`. uv installs its own Python; macOS ships none.
  Files fetched by `curl`/uv are not quarantined, so Gatekeeper does not prompt. Distribution:
  a wheel file (attached to a release), or the git repository.
- **Shortcut:** `pricemigrate install-shortcut` builds a tiny launcher app **on the user's Mac**
  (e.g. with `osacompile`) in `~/Applications/Price Migrator.app`, and offers to add it to the
  Dock. Built locally, it carries no quarantine flag. Verify this on a clean macOS user account.
- **Launch (`pricemigrate open`):** if `server.json` points at a live server, open the browser at
  it; otherwise start the server in the background (detached from any Terminal window), wait until
  it answers, then open the auth URL. Only one instance runs.
- **During a run** keep the Mac awake with `caffeinate -i -w <server pid>`.
- **Quit:** a Quit button in the app (asks for confirmation if a run is active, then stops it
  cleanly first). The server also exits after 2 hours idle with no job running.
- **Update:** `pricemigrate update` (or reinstall with `uv tool install --force`). The database
  schema carries a version number with forward migrations.
- On Windows, install with uv and create a per-user Start menu shortcut to pythonw.
  Use Windows byte-range locks, request idle sleep prevention from the job thread, and
  update with uv after quitting. Both platforms use the authenticated Quit route for CLI shutdown.

## 11. Testing

1. **Port `../scripts/tests/test_bulk.py` to pytest** against the core with the same fake-Stripe
   approach: pagination over 230+ subscriptions, multi-item (only the current-price item changes),
   truncated item list, already migrated, both prices, schedule, trialing, interval mismatch,
   pending update, two current-price items, canceled not scanned, rate-limit-then-success (same
   idempotency key), invalid-request failure, unexpected-exception failure, changed between
   preview and run, canceled since preview, test batch then full run, re-run after a fix (new keys,
   only the failed ones retried), verification counts, free → paid, discount with the same vs a
   different product, live/test mismatch.
2. **Port `test_http.py`**: the update's exact form encoding, `Idempotency-Key` and
   `Stripe-Version` headers, through the real SDK request stack with a fake HTTP client.
3. **Store and jobs**: events committed per subscription; crash mid-run (kill the worker) then
   resume, with no subscription updated twice (check events); one job at a time.
4. **Web security** with FastAPI's TestClient: no cookie → refused; wrong token; bad `Host`; POST
   with a foreign or missing `Origin`; GET cannot change state; key never appears in any response.
5. **Money formatting**: USD, EUR, JPY, KRW, null `unit_amount`.
6. **Sandbox acceptance** (manual, before every release): a script that seeds a Stripe sandbox with
   one subscription per review rule plus ~250 plain ones (test clocks help create trialing and
   past_due), then the full flow in the browser, then a check in the Dashboard that the migration
   created no invoices.
7. **Install test** on a clean macOS user account: the paste installs, the shortcut opens with no
   Gatekeeper prompt, Quit works, a second launch reuses the running server.

## 12. Milestones

Each ends with `uv run pytest` green and one line in `CLAUDE.md` under Progress.

1. **Core:** package skeleton, logic copied and refactored, tests 1, 2 and 5 green.
2. **Store + jobs:** SQLite schema, worker, events, resume; test 3.
3. **Web shell + security:** auth token, Host/Origin/CSRF, layout, mode banner; test 4.
4. **Connect + choose prices:** OS credential storage, key validation, price picker with blocking checks.
5. **Preview, run, report:** tables, test batch, typed confirmation, progress, stop, resume, verify, CSV.
6. **Launcher + install:** `open`, `quit`, `install-shortcut`, caffeinate, idle exit, update; test 7.
7. **Sandbox acceptance:** seed script, full pass (test 6), plain-language copy review, one-page
   user guide with screenshots.
8. Optional features (§3).

## 13. Security and data

- API keys only in the OS credential store (`keyring` service `PriceMigrate`, account = connection id).
- The database holds customer IDs, names and emails: private user profile on Windows, macOS data dir `0700` and database file `0600`, no
  copies anywhere else except exports the user downloads.
- Never log keys or request bodies containing them; strip `Authorization` from any error output.

## 14. Relationship to the command-line script

- `../scripts/`: `bulk_price_update.py` and its tests, a separate repo. It is the reference for
  the migration rules; edit it only on purpose, and keep its fixes in step with `core/`.

## 15. Open questions

- Create the new price in the app, or keep creating it in the Stripe Dashboard?
- Should customers in a free trial move by default?
- Emails in exports, or IDs and names only?
- Linux: what replaces the OS credential store, `caffeinate` and the launcher shortcut?
- Who updates the pinned Stripe API version when Stripe retires it, and how often?
