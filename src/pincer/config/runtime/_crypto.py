"""Encryption of secret setting values: AES-GCM with the level-1 key
`PINCER_SETTINGS_ENCRYPTION_KEY`.

A sealed value is urlsafe base64 of a 12-byte random nonce followed by the
ciphertext. The associated data binds it to its row (`key|profile_id`), so a
ciphertext copied into another row, or another identity's row, does not open.
`key_version` on the row names the key; there is one version today, and a
map of versions leaves room for rotation.
"""

from __future__ import annotations

import base64
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from pincer.config.runtime._model import SettingsError

KEY_VERSION = 1
_NONCE = 12


def _keys() -> dict[int, bytes]:
    """The configured keys by version; empty when no key is set."""
    from pincer.config import get_settings_relaxed

    raw = get_settings_relaxed().settings_encryption_key.get_secret_value()
    return {KEY_VERSION: base64.urlsafe_b64decode(raw.encode())} if raw else {}


def has_key() -> bool:
    return bool(_keys())


def _aad(key: str, profile_id: str | None) -> bytes:
    return f"{key}|{profile_id or ''}".encode()


def seal(plaintext: str, *, key: str, profile_id: str | None) -> tuple[str, int]:
    """(the sealed value, its key version). `SettingsError` when no key is set."""
    keys = _keys()
    if KEY_VERSION not in keys:
        raise SettingsError(
            "Secret settings cannot be saved: PINCER_SETTINGS_ENCRYPTION_KEY is not configured",
            {key: "the settings encryption key is not configured"},
        )
    nonce = os.urandom(_NONCE)
    sealed = AESGCM(keys[KEY_VERSION]).encrypt(nonce, plaintext.encode(), _aad(key, profile_id))
    return base64.urlsafe_b64encode(nonce + sealed).decode(), KEY_VERSION


def open_sealed(sealed: str, version: int | None, *, key: str, profile_id: str | None) -> str | None:
    """The plaintext, or None when the key is missing or does not open it."""
    secret = _keys().get(version or KEY_VERSION)
    if secret is None:
        return None
    try:
        raw = base64.urlsafe_b64decode(sealed.encode())
        return AESGCM(secret).decrypt(raw[:_NONCE], raw[_NONCE:], _aad(key, profile_id)).decode()
    except (InvalidTag, ValueError):
        return None
