"""API keys live only in the macOS Keychain (via keyring): service PriceMigrate, account =
the connection's keychain_account. Never in SQLite, logs or pages."""
from __future__ import annotations

import keyring
import keyring.errors

from .core.rules import Abort

SERVICE = "PriceMigrate"


class MissingKey(Abort):
    """The Keychain has no key for this connection (shown to the user like any Abort)."""


class KeychainError(Abort):
    """The Keychain refused to store or read a key."""


def set_key(account: str, api_key: str) -> None:
    if not account:
        raise ValueError("A Keychain account name is required.")
    try:
        keyring.set_password(SERVICE, account, api_key.strip())
    except keyring.errors.KeyringError as e:
        raise KeychainError("The key couldn't be saved in the macOS Keychain "
                            f"({type(e).__name__}). Nothing was saved.") from None


def get_key(account: str) -> str:
    try:
        key = keyring.get_password(SERVICE, account) if account else None
    except keyring.errors.KeyringError as e:
        raise KeychainError(f"The key couldn't be read from the macOS Keychain ({type(e).__name__}).") from None
    if not key:
        raise MissingKey("The Stripe key for this account is missing from the Keychain. "
                         "Open the account on the Home page and replace its key.")
    return key


def delete_key(account: str) -> None:
    try:
        keyring.delete_password(SERVICE, account)
    except keyring.errors.PasswordDeleteError:
        pass  # already gone
    except keyring.errors.KeyringError as e:
        raise KeychainError(f"The key couldn't be removed from the macOS Keychain ({type(e).__name__}). "
                            "You can delete the 'PriceMigrate' entry in Keychain Access.") from None


def io_for(connection: dict):
    """A StripeIO for a saved connection, with its key read from the Keychain now."""
    from .core.stripe_io import StripeIO
    return StripeIO(get_key(connection["keychain_account"]))
