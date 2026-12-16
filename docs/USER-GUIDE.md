# Price Migrator — how to move customers to a new price

Price Migrator moves your Stripe subscribers from one price to another. **Nobody is charged on
the day you run it**: each customer keeps paying their current price until their next renewal
date, then pays the new one. Anything unusual is put on a review list and left untouched.

Open **Price Migrator** from the Windows Start menu or from Applications on your Mac.
The app runs on your computer and opens in your default browser.

A price change goes through five steps, listed on the left of the page: **Prices**, **Preview**,
**Test batch**, **Move the rest** and **Report**. Each step shows its result under its name, and
the app always opens on the step with the next thing to do. Click a finished step to look at it
again.

## Before you start: a restricted key

The app works with a *restricted key* that can only do what it needs. In the Stripe Dashboard
open the **API keys** page and click **Create restricted key**, name it *Price Migrator*, and set
**Subscriptions: Write**, **Prices: Read**, **Products: Read**, **Customers: Read** (everything
else None). The app's Connect page repeats these steps.

Tip: do a first run in your Stripe **sandbox** (test mode). The app shows a green
**Practice mode** banner there, and a red **LIVE — real customers** banner with a live key.

## 1. Connect your Stripe account

Paste the key and click **Check and save**. The app checks it with Stripe and keeps it in
Windows Credential Manager or the macOS Keychain. You only do this once.

![Connect page](images/guide-1-connect.png)

## 2. Choose the prices

Tick the price (or prices) customers are on now on the left, and choose the one they should move
to on the right. Choices that would charge customers straight away (a different currency or
billing period, free to paid) are refused with an explanation. Then click **Continue to preview**.

![Choosing prices](images/guide-2-prices.png)

## 3. Read the preview

The preview looks every customer up in Stripe and changes nothing. It tells you how many will
move and how many **need your review**. The two tabs above the list switch between them: the
review list gives the reason for each (for example a scheduled change, or a discount that might
stop applying). Those are never changed: you can handle them yourself in Stripe with **Show in
Stripe**. Both lists can be downloaded. When you're happy, click **Continue to the test batch**.

![Preview](images/guide-3-preview.png)

## 4. Move a test batch, and check it

Click **Move the test batch** (5 customers). Open each with **Show in Stripe**: the subscription
should show the new price, and there should be no new invoice. Then tick
*I've checked the test batch* and click **Continue: move the other …**.

![Test batch](images/guide-4-batch.png)

## 5. Move the rest

Click **Move … customers**. A progress bar shows how many have moved. Every customer is checked in Stripe again right before
it is changed; anything that changed since the preview goes to the review list.

- You can close the browser tab: the move keeps going. Open the app again to see it.
- **Keep your computer on and the lid open** until it finishes (about 10 minutes per thousand customers).
  The app requests that your computer stay awake while it works. Closing the lid can still put it to sleep.
- **Stop** pauses after the current customer. **Resume** carries on where it stopped; nobody is
  moved twice.

![Moving](images/guide-5-progress.png)

## 6. The report

When the move finishes, the app checks every customer in Stripe again and shows the report: how
many are on the new price, and anyone who isn't, with the reason. **Check again** repeats the
check at any time; **Download report** saves it as a spreadsheet.

![Report](images/guide-6-report.png)

When you are done, click **Quit** (top right). If a move is still running, it asks first.
