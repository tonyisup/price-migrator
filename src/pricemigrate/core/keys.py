"""Checking a pasted Stripe key before it is saved (SPEC §4.2, §8).

Live keys must be restricted. Full sandbox keys require explicit consent.
The checks are cheap reads (lists of at most one object); write permission can't be checked
without writing, so a missing "Subscriptions: Write" shows up as a failed test-batch row instead,
with nothing changed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import stripe

from .stripe_io import StripeIO, explain_error

# The Dashboard permission each probe needs, in the words the Dashboard uses.
PERMISSIONS = {
    "prices": "Prices: Read",
    "products": "Products: Read",
    "subscriptions": "Subscriptions: Write",
    "customers": "Customers: Read",
}

_RESTRICTED = re.compile(r"rk_(live|test)_[A-Za-z0-9]{10,}")


class KeyProblem(Exception):
    """The key can't be used. The message is plain language and never contains the key."""


@dataclass(frozen=True)
class KeyCheck:
    live: bool
    account_id: str | None    # None if the key isn't allowed to read the account
    account_name: str | None


def clean_key(raw: str) -> str:
    """The pasted text without surrounding or embedded whitespace (copying can add line breaks)."""
    return "".join((raw or "").split())


def format_problem(key: str, *, allow_test_secret: bool = False) -> str | None:
    """Why this text isn't a usable restricted key, or None if it looks right."""
    if not key:
        return "Paste a key first."
    if key.startswith("sk_test_"):
        if not allow_test_secret:
            return ("This is a full secret key for a sandbox. Review the warning, tick the sandbox box "
                    "and paste the key again, or use a restricted test key.")
        if not re.fullmatch(r"sk_test_[A-Za-z0-9]{10,}", key):
            return "That sandbox key looks incomplete. Copy the full test key again."
        return None
    if key.startswith("sk_live_"):
        return ("That is a full secret key, which can do anything in your Stripe account. For safety this "
                "app requires a restricted live key (rk_live_…).")
    if key.startswith(("pk_live_", "pk_test_")):
        return "That is a publishable key (it starts with pk_). This app needs a restricted key (it starts with rk_)."
    if key.startswith("whsec_"):
        return "That is a webhook signing secret. This app needs a restricted key (it starts with rk_)."
    if not _RESTRICTED.fullmatch(key):
        return "That doesn't look like a Stripe restricted key. It should start with rk_live_ or rk_test_."
    return None


def check_key(io: StripeIO) -> KeyCheck:
    """Validate the key with read calls; raise KeyProblem with what to fix."""
    missing, seen = [], []
    for resource, permission in PERMISSIONS.items():
        try:
            seen += io.probe(resource)
        except stripe.AuthenticationError:
            raise KeyProblem("Stripe did not accept this key. It may have been deleted or rolled, or not "
                             "copied completely. Copy it again from the Stripe Dashboard.") from None
        except stripe.PermissionError:
            missing.append(permission)
        except stripe.StripeError as e:
            raise KeyProblem(explain_error(e)) from None
    if missing:
        raise KeyProblem("This key is missing permissions: " + ", ".join(missing) + ". In the Stripe Dashboard, "
                         "edit the key, set these, save, and paste it again.")
    if any(bool(o.get("livemode")) != io.live for o in seen if "livemode" in o):
        raise KeyProblem("Stripe returned data from the other mode (Practice vs Live) than the key says. "
                         "Nothing was saved.")
    account_id = account_name = None
    try:
        acct = io.retrieve_account()
    except stripe.StripeError:
        pass  # optional: a restricted key usually can't read the account; the name is a nicety
    else:
        account_id = acct.get("id")
        account_name = (((acct.get("settings") or {}).get("dashboard") or {}).get("display_name")
                        or (acct.get("business_profile") or {}).get("name"))
    return KeyCheck(live=io.live, account_id=account_id, account_name=account_name)
