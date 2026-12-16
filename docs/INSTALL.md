# Installing Price Migrator on Windows and macOS

For whoever installs it: yourself, or someone helping you on a call (it is done once). The guide to
using the app, with screenshots, is [USER-GUIDE.md](USER-GUIDE.md).

Use the **0.3.0 wheel** on Windows or macOS for the built-in demo.
Save `pricemigrate-0.3.0-py3-none-any.whl` in Downloads. Developers can build it with
`uv build --wheel`. Installation needs internet access for Python and dependencies.

## Windows

Open PowerShell as your usual user. If you don't have [uv](https://docs.astral.sh/uv/getting-started/installation/),
run `winget install --id=astral-sh.uv -e`, then close and reopen PowerShell.

Paste this block. If your Downloads folder is elsewhere, change the first line.

```powershell
$wheel = Join-Path $HOME 'Downloads\pricemigrate-0.3.0-py3-none-any.whl'
uv tool install --force $wheel
if ($LASTEXITCODE -eq 0) {
    & (Join-Path (uv tool dir --bin) 'pricemigrate.exe') install-shortcut
}
```

Open **Start**, search for **Price Migrator**, then click it. You can pin it to Start.
If the shortcut fails, run `& (Join-Path (uv tool dir --bin) 'pricemigrate.exe') open`
in PowerShell to see the error. Use `status` or `quit` in place of `open` to check or stop it.

- **Update** by quitting the app, changing the filename in the block above to the new
  wheel, and running the block again. Run uv directly so Windows can replace the executable.
- **Data** lives in `%LOCALAPPDATA%\PriceMigrate` under your user profile.
  Keys are in Credential Manager → Windows Credentials → Generic Credentials.
- **Uninstall** by quitting, running `uv tool uninstall pricemigrate`, then removing
  `Price Migrator.lnk` from `shell:programs` in File Explorer. To erase history and saved
  keys too, delete the data folder and the credentials named `PriceMigrate` or ending in
  `@PriceMigrate`. Revoke unused restricted keys in Stripe.

### Windows test on a clean user profile

1. Install the wheel, close PowerShell and open the Start menu shortcut twice.
   Check that both tabs use the same port and that the app stays open.
2. Connect a sandbox account. Quit and reopen, then preview using the saved connection.
3. Run a sandbox test batch. Check that the screen can turn off without the PC sleeping.
   During a longer move, quit and reopen. Check the remaining count before resuming.
4. Export a CSV, check the report, then reinstall the wheel and verify that history remains.

## macOS

With the wheel in Downloads:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh && ~/.local/bin/uv tool install ~/Downloads/pricemigrate-0.3.0-py3-none-any.whl && ~/.local/bin/pricemigrate install-shortcut
```

- uv installs its own Python (macOS ships none) into `~/.local/share/uv`.
- `install-shortcut` builds `~/Applications/Price Migrator.app` on the Mac itself (no quarantine
  flag, so no Gatekeeper prompt) and asks whether to add it to the Dock (`--dock` / `--no-dock`
  to skip the question).

## Everyday use on either platform

- Click **Try with sample data** on Home to practice without a Stripe account.

- Click **Price Migrator** (Start menu, Dock or `~/Applications`). It starts the app in the background if it
  isn't running, then opens it in the default browser. A second click reuses the running app.
- **Quit** in the app's top bar. If a run is in progress it asks first, then stops after the
  customer being changed right now. Everything is saved; Resume is on the Home page.
- The app also quits by itself after 2 hours with no use and nothing running.
- While a preview, run or check is running, the app requests that the computer stay awake.
  Closing a laptop lid can still put it to sleep: keep it open (and plugged in) during a long run.

Terminal equivalents: `pricemigrate open`, `pricemigrate quit`, `pricemigrate status`.

## Update on macOS

```sh
~/.local/bin/pricemigrate update --from ~/Downloads/pricemigrate-0.3.0-py3-none-any.whl
```

(`pricemigrate update` with no `--from` runs `uv tool upgrade pricemigrate`, which suits the git
option.) Quit the app first; the database is upgraded automatically on the next start.

## Where things are on macOS

| What | Where |
|---|---|
| App code | `~/.local/share/uv/tools/pricemigrate` (command: `~/.local/bin/pricemigrate`) |
| Shortcut | `~/Applications/Price Migrator.app` |
| Database, log, running-server info | `~/Library/Application Support/PriceMigrate` (folder `0700`, files `0600`) |
| API keys | macOS Keychain, service `PriceMigrate` (Keychain Access → search "PriceMigrate") |

## Uninstall on macOS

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
