"""API keys live only in the OS credential store (via keyring): service PriceMigrate, account =
the connection's keychain_account. Never in SQLite, logs or pages."""
from __future__ import annotations

import sys

import keyring
import keyring.errors

from .core.rules import Abort

SERVICE = "PriceMigrate"
WINDOWS = sys.platform == "win32"
STORE_NAME = "Windows Credential Manager" if WINDOWS else "the Keychain"
MANAGER = "Credential Manager" if WINDOWS else "Keychain Access"
BACKEND_ERRORS = (keyring.errors.KeyringError, OSError, RuntimeError)
if WINDOWS:
    # WinVault propagates native failures (including denied access) outside KeyringError.
    from win32ctypes.pywin32 import pywintypes
    BACKEND_ERRORS += (pywintypes.error,)


def _backend():
    if WINDOWS:
        from keyring.backends.Windows import WinVaultKeyring
        vault = WinVaultKeyring()
        vault.persist = "local machine"  # keep credentials on this PC, even for roaming profiles
        return vault
    return keyring.get_keyring()


class MissingKey(Abort):
    """The Keychain has no key for this connection (shown to the user like any Abort)."""


class KeychainError(Abort):
    """The Keychain refused to store or read a key."""


def set_key(account: str, api_key: str) -> None:
    if not account:
        raise ValueError("A Keychain account name is required.")
    try:
        _backend().set_password(SERVICE, account, api_key.strip())
    except BACKEND_ERRORS as e:
        raise KeychainError(f"The key couldn't be saved in {STORE_NAME} "
                            f"({type(e).__name__}). Nothing was saved.") from None


def get_key(account: str) -> str:
    try:
        key = _backend().get_password(SERVICE, account) if account else None
    except BACKEND_ERRORS as e:
        raise KeychainError(f"The key couldn't be read from {STORE_NAME} ({type(e).__name__}).") from None
    if not key:
        raise MissingKey(f"The Stripe key for this account is missing from {STORE_NAME}. "
                         "Open the account on the Home page and replace its key.")
    return key


def delete_key(account: str) -> None:
    try:
        _backend().delete_password(SERVICE, account)
    except keyring.errors.PasswordDeleteError:
        pass  # already gone
    except BACKEND_ERRORS as e:
        raise KeychainError(f"The key couldn't be removed from {STORE_NAME} ({type(e).__name__}). "
                            f"You can delete the 'PriceMigrate' entry in {MANAGER}.") from None


def io_for(connection: dict):
    """A StripeIO for a saved connection, with its key read from the Keychain now."""
    from .core.stripe_io import StripeIO
    return StripeIO(get_key(connection["keychain_account"]))
