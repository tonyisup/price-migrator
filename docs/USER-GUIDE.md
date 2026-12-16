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

## Try it first without a Stripe account

Click **Try with sample data** on Home. The blue **Demo** banner means this exercise runs
entirely on your computer. It uses 250 fictional Book Club subscriptions and never contacts Stripe.

![Home with the Try with sample data button](images/guide-0-demo.png)

1. Leave the $10 and $15 monthly prices selected and click **Continue to preview**.
2. Look at **Needs review**. By default, 240 customers can move and 10 stay put. If you include
   free trials and update the preview, another five qualify.
3. Move the test batch of five. Check the price per seat and quantity in the table,
   tick the confirmation box and continue.
4. Start the rest. Try **Stop**, then return to Home and choose **Resume demo**.
   When it finishes, download the report. Demo exports are marked as sample data.

![Book Club demo with both prices selected](images/guide-demo-prices.png)

Home keeps demos separate from Stripe history. **Start a new demo** gives you a fresh set of
customers. The exercise teaches the controls. It cannot check your Stripe permissions or invoices.

## Choose a Stripe key

**For sandbox practice**, use the account picker in Stripe to **Switch to sandbox** and select
an existing sandbox or create one. You need test subscriptions there to practice a move.
Use a restricted test key (`rk_test_`) if possible. For a full sandbox key (`sk_test_`),
expand **Using a full sandbox key?** and confirm that you understand its access before saving.
The green **Practice mode** banner means the app is connected to Stripe test data.

**For live customers**, use a restricted key (`rk_live_`). Check for the red **LIVE** banner.
Full live keys are refused. Never send a key by email or chat.

1. Open [API keys](https://dashboard.stripe.com/apikeys) for the correct account.
   Choose **Create secret key** or **Create restricted key**.
2. If asked, choose **Sharing with a third-party service**. Enter **Price Migrator** as the
   vendor and `https://github.com/tonyisup/price-migrator` as the URL.
3. Choose **Custom permissions** for this account. Set **Subscriptions** to **Write** and
   **Prices**, **Products** and **Customers** to **Read**. Leave everything else at **None**.
4. Name the key **Price Migrator**, review the permissions, create the key and copy it directly
   into the app. See [Stripe’s API key guide](https://docs.stripe.com/keys) for more detail.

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
