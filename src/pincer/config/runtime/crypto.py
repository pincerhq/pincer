"""Encryption of secret setting values: AES-GCM with the level-1 key
`PINCER_SETTINGS_ENCRYPTION_KEY`.

A sealed value is urlsafe base64 of a 12-byte random nonce followed by the
ciphertext. The associated data is the row's own `id`, so a ciphertext copied
into another row (another field, another identity) does not open, while the
row itself can change its key (a `RENAMED` migration) or its profile (an
identity merge) without being sealed again. `key_version` on the row records
which key sealed it; there is one key today, and a sealed value of another
version is refused rather than guessed at.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from pincer.config.runtime.model import SettingsError

KEY_VERSION = 1
_NONCE = 12


@dataclass(frozen=True)
class Sealed:
    """An encrypted secret as stored: the `secret` and `key_version` columns."""

    value: str
    key_version: int


def generate_key() -> str:
    """A new `PINCER_SETTINGS_ENCRYPTION_KEY` value: 32 random bytes, urlsafe base64."""
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def decode_key(raw: str) -> bytes | None:
    """The key of a `PINCER_SETTINGS_ENCRYPTION_KEY` value; None when it is empty."""
    return base64.urlsafe_b64decode(raw.encode()) if raw else None


def _key() -> bytes | None:
    from pincer.config import get_settings_relaxed

    return decode_key(get_settings_relaxed().settings_encryption_key.get_secret_value())


def has_key() -> bool:
    return _key() is not None


def seal(plaintext: str, *, row_id: str, key: str) -> Sealed:
    """Seal `plaintext` for the row `row_id`. `SettingsError` (naming the
    setting `key`) when no encryption key is configured."""
    secret = _key()
    if secret is None:
        raise SettingsError(
            "Secret settings cannot be saved: PINCER_SETTINGS_ENCRYPTION_KEY is not configured",
            {key: "the settings encryption key is not configured"},
        )
    nonce = os.urandom(_NONCE)
    sealed = AESGCM(secret).encrypt(nonce, plaintext.encode(), row_id.encode())
    return Sealed(base64.urlsafe_b64encode(nonce + sealed).decode(), KEY_VERSION)


def open_sealed(sealed: Sealed, *, row_id: str, key: bytes | None = None) -> str | None:
    """The plaintext, or None when the key is missing, of another version, or
    does not open it. `key` defaults to the configured one."""
    secret = key if key is not None else _key()
    if secret is None or sealed.key_version != KEY_VERSION:
        return None
    try:
        raw = base64.urlsafe_b64decode(sealed.value.encode())
        return AESGCM(secret).decrypt(raw[:_NONCE], raw[_NONCE:], row_id.encode()).decode()
    except (InvalidTag, ValueError):
        return None
