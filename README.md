# Price Migrator

A local web app for Windows and macOS that moves Stripe subscribers from one price to another, safely, for
example for a price increase. It is meant for people who run their business on Stripe Billing and
want to change prices without a developer or a terminal. It runs on your computer and opens in
your browser. Your Stripe key stays in Windows Credential Manager or the macOS Keychain.

- **Try with sample data** on Home to practice the full flow with 250 simulated customers.
  No Stripe account, API key or sandbox is needed. Demo history is saved locally.
- **Nobody is charged on the day it runs.** Each change uses `proration_behavior=none`, so a
  customer keeps paying the current price until their next renewal, then pays the new one. The
  item's quantity, discounts and tax rates are kept.
- **Anything unusual is left alone** and listed for review with a plain-language reason. That
  includes a subscription schedule, a pending update, a discount that might stop applying,
  automatic tax with no tax setting on the new price, and more than one item on the current
  price.
- **Stripe is the source of truth.** Each subscription is re-checked in Stripe right before it
  is changed, and the whole plan is checked again afterwards.
- **Flow:** preview (read-only), then a test batch of 5 to check by hand, then the rest, with
  Stop and Resume. A report and CSV exports come at the end.

> **Use at your own risk.** This tool changes subscriptions in your Stripe account. It is built
> to leave anything unusual alone, but it comes with **no warranty** (see [LICENSE](LICENSE)).
> Do a practice run on a Stripe sandbox first, check the test batch in the Stripe Dashboard
> before moving the rest, and keep the CSV exports.

## What it does not do (yet)

- **One kind of change:** customers on one or more current prices move to one new price with the
  same currency, billing interval and usage type. No quantity, coupon or interval changes,
  nothing that charges now, no Subscription Schedules, no Stripe Connect platforms.
- **Live accounts require restricted keys.** The Connect page lists the four permissions.
  In a sandbox, you can also use a full test key after acknowledging the warning.
- It is tested against Stripe API version `2026-11-18.endive` (stripe-python 17.1.0), which is
  pinned.

## Documents

| For | Read |
| --- | --- |
| Using the app, with screenshots | [docs/USER-GUIDE.md](docs/USER-GUIDE.md) |
| Installing on Windows or macOS, updating, uninstalling | [docs/INSTALL.md](docs/INSTALL.md) |
| Testing a release against a Stripe sandbox | [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) |
| Working on the code | [SPEC.md](SPEC.md), [CLAUDE.md](CLAUDE.md) |

Prefer the command line? The migration rules come from `bulk_price_update.py`, a single-file
script with the same safeguards (dry run, canary batch, verify), published separately.

## Development

Requires [uv](https://docs.astral.sh/uv/). Python 3.12 and the dependencies are installed by uv.

```sh
uv run pytest                  # the test suite (no network: Stripe is faked)
uv run pricemigrate open       # start the app in the background and open it in the browser
uv run pricemigrate status     # is it running, and on which port
uv run pricemigrate quit       # stop it (a running move stops after the current customer)
uv build --wheel               # the installable file (see docs/INSTALL.md)
```

Set `PRICEMIGRATE_DATA_DIR` to a scratch folder to keep a test run's database separate from
the real one. Use a **restricted key** (`rk_test_…` for a sandbox).

## How it is built

- **Stack:** Python with FastAPI and Jinja templates, plus [htmx](https://htmx.org) vendored in
  `web/static/` (no Node, no CDN). Data is kept in SQLite, and the Stripe key in the OS credential store.
- **Code layout** (`src/pricemigrate/`):
  - `core/`: the migration logic (scan, rules, plan, apply, verify), independent of the web layer.
  - `store.py`, `jobs.py`: the database and the single background job runner.
  - `web/`: pages, security middleware and CSV exports.
  - `launcher.py`, `server.py`: the `pricemigrate` command and the background server.
- **Security:** the server listens on 127.0.0.1 only. Each launch has its own token, which
  becomes an HttpOnly cookie. Host, Origin and CSRF checks run on every request.
- **Tests:** `tests/`, with a fake Stripe that behaves like the real one where it matters (for
  example, a price change without a quantity resets the quantity to 1).
  `sandbox/seed.py` fills a Stripe sandbox for the manual acceptance run.

Never commit API keys, `.env`, the SQLite database or exported customer data (`.gitignore`
covers the usual names).

## License

[MIT](LICENSE). Stripe is a trademark of Stripe, Inc. This project is not affiliated with,
endorsed by or sponsored by Stripe.
