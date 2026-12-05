# Installing Price Migrator (Mac)

For whoever installs it: yourself, or someone helping you on a call (it is done once). The guide to
using the app, with screenshots, is [USER-GUIDE.md](USER-GUIDE.md).

## Distribution

Install from the **wheel file** (`pricemigrate-<version>-py3-none-any.whl`), attached to each
release or built with `uv build --wheel`. An update is a new file. A browser-downloaded wheel
carries a quarantine flag, but it is a data file: uv unpacks it without the flag and nothing
Gatekeeper checks is involved. (Alternative: install straight from the repository with
`uv tool install git+<repository URL>`.)

## Install (one paste into Terminal)

With the wheel in Downloads:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh && ~/.local/bin/uv tool install ~/Downloads/pricemigrate-0.1.0-py3-none-any.whl && ~/.local/bin/pricemigrate install-shortcut
```

- uv installs its own Python (macOS ships none) into `~/.local/share/uv`.
- `install-shortcut` builds `~/Applications/Price Migrator.app` on the Mac itself (no quarantine
  flag, so no Gatekeeper prompt) and asks whether to add it to the Dock (`--dock` / `--no-dock`
  to skip the question).

## Everyday use

- Click **Price Migrator** (Dock or `~/Applications`). It starts the app in the background if it
  isn't running, then opens it in the default browser. A second click reuses the running app.
- **Quit** in the app's top bar. If a run is in progress it asks first, then stops after the
  customer being changed right now. Everything is saved; Resume is on the Home page.
- The app also quits by itself after 2 hours with no use and nothing running.
- While a preview, run or check is running, the Mac is kept awake (`caffeinate -i`). Closing a
  laptop's lid still sleeps it: keep it open (and plugged in) during a long run.

Terminal equivalents: `pricemigrate open`, `pricemigrate quit`, `pricemigrate status`.

## Update

```sh
~/.local/bin/pricemigrate update --from ~/Downloads/pricemigrate-0.2.0-py3-none-any.whl
```

(`pricemigrate update` with no `--from` runs `uv tool upgrade pricemigrate`, which suits the git
option.) Quit the app first; the database is upgraded automatically on the next start.

## Where things are

| What | Where |
|---|---|
| App code | `~/.local/share/uv/tools/pricemigrate` (command: `~/.local/bin/pricemigrate`) |
| Shortcut | `~/Applications/Price Migrator.app` |
| Database, log, running-server info | `~/Library/Application Support/PriceMigrate` (folder `0700`, files `0600`) |
| API keys | macOS Keychain, service `PriceMigrate` (Keychain Access → search "PriceMigrate") |

## Uninstall

```sh
~/.local/bin/pricemigrate quit; ~/.local/bin/uv tool uninstall pricemigrate; rm -rf ~/Applications/"Price Migrator.app"
```

Then, if the history is no longer wanted, delete `~/Library/Application Support/PriceMigrate`, and
delete the `PriceMigrate` entries in Keychain Access. Also delete the restricted keys in the Stripe
Dashboard.

## Install test (SPEC §11, test 7) — on a clean macOS user account

1. [ ] Create a new standard user in System Settings → Users & Groups; log in as that user.
2. [ ] Copy the wheel to its Downloads (AirDrop or a browser download is fine).
3. [ ] Run the one-paste install above in Terminal. Answer **y** to the Dock question.
4. [ ] Click the Dock icon: the browser opens on Home with no Gatekeeper or "unidentified developer"
       prompt, and the grey "No Stripe account selected" banner.
5. [ ] Click the icon again: the same app opens (`pricemigrate status` shows one instance; the
       port is unchanged).
6. [ ] Close Terminal, click the icon again: it still works (the server doesn't depend on Terminal).
7. [ ] Connect a sandbox restricted key; the Keychain may ask once to allow access ("Always Allow").
8. [ ] Quit from the app: the page says it has quit; `pricemigrate status` says it isn't running.
9. [ ] Click the icon after Quit: it starts again.
10. [ ] Run `pricemigrate update --from <same wheel>`, then open again: history and connection are still there.
11. [ ] Uninstall as above; the Dock icon shows a question mark (remove it from the Dock).
