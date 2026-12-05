# Sandbox acceptance (SPEC §11, test 6) — before every release

Uses a Stripe **sandbox** only. Two keys:

- a sandbox **secret key** (`sk_test_…`) for `sandbox/seed.py` only. It needs broad write access
  (products, prices, customers, payment methods, subscriptions, schedules, coupons, test clocks,
  billing meters, tax settings) and never goes into the app, which refuses `sk_` keys;
- a sandbox **restricted key** (`rk_test_…`) for the app, with the four permissions from its
  Connect page.

Keep both in files outside the repo; the script takes `--key-file` and never prints the key.

## 1. Fill the sandbox

```sh
uv run python sandbox/seed.py --key-file ~/seed-key seed
```

It refuses to run twice (run `cleanup` first). It prints what it created and anything it could
not (for example automatic tax if Stripe Tax can't be enabled in that sandbox). The scenario is
in the script's docstring: 250 subscriptions that move (every sixth with quantity 2–4), plus one
per review rule. `seed --plain 2500` makes a bigger account (about 20 minutes to create). Then,
right before step 3:

```sh
uv run python sandbox/seed.py --key-file ~/seed-key add-trial-endings
```

Things learned in the first run (2026-12-04):

- **Test-clock subscriptions are invisible to list calls** unless the call filters by that clock,
  so the past_due and paused cases made with test clocks never reach the app (or any real
  scan). `add-trial-endings` makes two real-time cases instead: a trial that ends in ~90 s with a
  declining card (it stays `active` for about an hour, until Stripe attempts payment) and one
  that pauses when its trial ends without a payment method. Run it shortly before the preview.
- **Automatic tax needs a default tax code** in the sandbox's tax settings; the seed sets one
  (`txcd_10103001`) with the head office address. If it still fails, `add-auto-tax` retries that
  case alone.
- **Stripe resets an item's quantity to 1** when its price changes without a quantity. The first
  run moved 42 multi-seat customers to quantity 1 (the report flagged every one of them). The
  app and `../scripts/bulk_price_update.py` now send the current quantity with each change and
  check it afterwards.
- **`Referrer-Policy: no-referrer` breaks every form** in a real browser: browsers then send
  `Origin: null`, which the Origin check refuses. The app uses `same-origin` (with a test).

Scale run (2026-12-05), `seed --plain 2500`: 2,516 subscriptions scanned, 2,505 moved (417 with
quantity 2–4), 11 left for review, 0 failed, 0 new invoices or pending items.

| Step | Time in a sandbox |
| --- | --- |
| Preview (read-only scan) | 21 s |
| Test batch of 5 | 3 s |
| Moving | about 113 customers a minute (about 9 minutes per thousand) |
| Final check after the move | 4 min 10 s |

Tables, search, sorting and the 750 KB CSV all answered in about 20 ms at this size. Stop
paused cleanly after 888; quitting and reopening the app, then Resume, finished the rest with
nobody moved twice. Fixed in this run: right after Move the page said "Moving the test batch…"
for a full move (the run is recorded only after a Stripe call; the page now asks the running job).

## 2. Run the app on a scratch data folder

```sh
export PRICEMIGRATE_DATA_DIR=/tmp/pm-acceptance
uv run pricemigrate open
```

## 3. The flow in the browser

1. Connect the restricted key. Expect the account name (or the "Practice account" label) and
   the green Practice banner.
2. Start a price change. In the picker check the blocks: Pro yearly, Pro monthly (EUR), Pro free
   tier and Pro usage (metered) as current price with Pro 2027 as new are each refused with an
   explanation. Then choose **Pro monthly $10** and **Pro monthly (legacy) $12** → **Pro 2027 $15**.
   Expect the tax-setting warning (the new price has none).
3. Record each subscription's latest invoice (before anything moves, and after the
   `add-trial-endings` trials have ended, otherwise their trial-end invoice shows up in step 9):
   `uv run python sandbox/seed.py --key-file ~/seed-key snapshot /tmp/pm-before.json`
4. Preview. Expect about 255 to move and 11 to review: trialing (×3), paused, both prices, two
   current prices, schedule, pending update, discount (×2, different product), automatic tax.
   The canceled subscription and the one already on the new price don't appear. The tax-setting
   warning shows once.
5. Tick "Also move customers in a free trial" and Update preview: 258 move, 8 to review.
6. Test batch of 5. Open a couple with Show in Stripe: new price, no new invoice.
7. Tick "I've checked", move the rest. Stop it part way, then Resume.
8. Report: every customer in the plan is on the new price **with their quantity unchanged**
   (the report lists any quantity difference); the still-on-current list equals the review list
   (minus the trial customers if they were ticked). Download the three CSVs and open them in Numbers/Excel.
9. `uv run python sandbox/seed.py --key-file ~/seed-key check /tmp/pm-before.json` must report
   **0 subscriptions with a new invoice** and **0 pending invoice items**.
10. `seed.py status` shows the seed subscriptions and their prices.

## 4. Clean up

```sh
uv run python sandbox/seed.py --key-file ~/seed-key cleanup
rm -rf /tmp/pm-acceptance
security delete-generic-password -s PriceMigrate -a 1   # the app's Keychain entry for the scratch run
```

Then delete both keys in the Stripe Dashboard if they were made only for this run.
