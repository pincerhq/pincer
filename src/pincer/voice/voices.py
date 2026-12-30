"""
ElevenLabs voice management — list, fetch, validate, sample synthesis (Sprint 4).

Backs `pincer voice list` / `pincer voice test`, the doctor voice checks, and
the startup validation that makes a bad voice ID fail loudly before the first
call instead of mid-call. Synchronous httpx on purpose: every caller (typer
CLI, doctor, startup wiring) is sync or can afford the one-off blocking call.

The two lookups (`list_voices`, `get_voice`) go through the sync cached client
(`pincer.core.cache.client`): a 200 is reused for `PINCER_CACHE_DEFAULT_TTL`
seconds, keyed per API key, so `pincer voice list`, the doctor checks and the
startup validation don't ask ElevenLabs the same thing over and over. Errors
and missing voices are never cached; synthesis (POST) never is.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

API_BASE = "https://api.elevenlabs.io"
REQUEST_TIMEOUT_S = 10.0

# Shared by the startup messages and `pincer doctor`
# (a refused voice may also mean a bad key, no quota left or an ElevenLabs outage)
SET_VOICE_ID_HINT = (
    "Check the ElevenLabs API key, plan and quota (the log has the HTTP status), "
    "or run `pincer voice list` and set PINCER_ELEVENLABS_VOICE_ID"
)
FIX_VOICE_ID_HINT = "Run `pincer voice list` and fix PINCER_ELEVENLABS_VOICE_ID / _EN / _DE / _UK"
SUBSTITUTE_VOICE_HINT = (
    "Set PINCER_ELEVENLABS_VOICE_ID or the language's own _EN / _DE / _UK voice, "
    "or drop the language from PINCER_VOICE_SUPPORTED_LANGUAGES"
)


class VoiceLookupError(Exception):
    """Network/transport failure talking to ElevenLabs — NOT proof a voice is bad."""


@dataclass
class VoiceInfo:
    voice_id: str
    name: str
    category: str  # premade | cloned | professional | generated
    languages: list[str] = field(default_factory=list)
    #: The voice's own primary language ("de", "en", ...). ConversationRelay
    #: picks its voice by CALL language, and Twilio only accepts a voice whose
    #: language matches — so this is what a configured voice must be checked
    #: against, not the long `languages` list (which every multilingual voice
    #: fills with dozens of sample languages).
    primary_language: str = ""


def _headers(api_key: str) -> dict[str, str]:
    return {"xi-api-key": api_key}


def _lookup_client(timeout: float) -> Any:
    """An httpx client for the GET lookups, cached per API key (see the module docstring)."""
    from pincer.config import get_settings_relaxed
    from pincer.core.cache.client import cached_client

    return cached_client(
        get_settings_relaxed(), "elevenlabs", key_headers=("xi-api-key",), base_url=API_BASE, timeout=timeout
    )


def _parse_voice(data: dict[str, Any]) -> VoiceInfo:
    languages = [
        str(entry.get("language", "")) for entry in data.get("verified_languages") or [] if entry.get("language")
    ]
    labels = data.get("labels") or {}
    return VoiceInfo(
        voice_id=str(data.get("voice_id", "")),
        name=str(data.get("name", "")),
        category=str(data.get("category", "")),
        languages=languages,
        primary_language=str(labels.get("language", "") or "").strip().lower()[:2],
    )


def list_voices(api_key: str) -> list[VoiceInfo]:
    """All voices visible to the account (GET /v2/voices, paginated).

    This is how users find the ID of their own cloned voice.
    """
    import httpx

    voices: list[VoiceInfo] = []
    params: dict[str, Any] = {"page_size": 100}
    try:
        with _lookup_client(REQUEST_TIMEOUT_S) as client:
            while True:
                resp = client.get("/v2/voices", headers=_headers(api_key), params=params)
                resp.raise_for_status()
                body = resp.json()
                voices.extend(_parse_voice(v) for v in body.get("voices", []))
                token = body.get("next_page_token")
                if not token or not body.get("has_more"):
                    break
                params["next_page_token"] = token
    except httpx.HTTPStatusError as e:
        raise VoiceLookupError(f"ElevenLabs /v2/voices returned {e.response.status_code}") from e
    except httpx.HTTPError as e:
        raise VoiceLookupError(f"ElevenLabs unreachable: {e}") from e
    return voices


def get_voice(api_key: str, voice_id: str) -> VoiceInfo | None:
    """Fetch one voice by ID. None = the account has no such voice (any
    non-200 API answer); VoiceLookupError = could not ask (network)."""
    import httpx

    try:
        with _lookup_client(REQUEST_TIMEOUT_S) as client:
            resp = client.get(f"/v1/voices/{voice_id}", headers=_headers(api_key))
    except httpx.HTTPError as e:
        raise VoiceLookupError(f"ElevenLabs unreachable: {e}") from e
    if resp.status_code != 200:
        return None
    return _parse_voice(resp.json())


def synthesize_sample(
    api_key: str,
    voice_id: str,
    text: str,
    model: str = "eleven_flash_v2_5",
    output_format: str = "wav_16000",
) -> bytes:
    """Non-streaming synthesis for `pincer voice test` sample files.

    `ulaw_8000` gives telephony parity (some voices sound very different at
    8kHz mu-law than in the ElevenLabs web preview); `wav_16000` is playable.
    """
    import httpx

    try:
        with httpx.Client(base_url=API_BASE, timeout=60.0) as client:
            resp = client.post(
                f"/v1/text-to-speech/{voice_id}",
                headers=_headers(api_key),
                params={"output_format": output_format},
                json={"text": text, "model_id": model},
            )
            resp.raise_for_status()
            return resp.content
    except httpx.HTTPStatusError as e:
        raise VoiceLookupError(
            f"ElevenLabs synthesis failed ({e.response.status_code}): {e.response.text[:200]}"
        ) from e
    except httpx.HTTPError as e:
        raise VoiceLookupError(f"ElevenLabs unreachable: {e}") from e


def probe_voice(api_key: str, voice_id: str, model: str = "eleven_flash_v2_5") -> bool:
    """True if the voice can actually synthesize (minimal one-character request).

    Public-library and default voices synthesize by ID without appearing in
    the account's /v1/voices, so a metadata 404 alone doesn't condemn a voice.
    False = the API refused; VoiceLookupError = could not ask (network).
    """
    import httpx

    try:
        with httpx.Client(base_url=API_BASE, timeout=30.0) as client:
            resp = client.post(
                f"/v1/text-to-speech/{voice_id}",
                headers=_headers(api_key),
                params={"output_format": "ulaw_8000"},
                json={"text": ".", "model_id": model},
            )
    except httpx.HTTPError as e:
        raise VoiceLookupError(f"ElevenLabs unreachable: {e}") from e
    if resp.status_code != 200:
        logger.warning("ElevenLabs refused voice %s: HTTP %s %s", voice_id, resp.status_code, resp.text[:200])
        return False
    return True


def voice_usable(api_key: str, voice_id: str) -> bool:
    """Whether a voice ID is usable by this account: in My Voices, or a
    library/default voice that passes the synthesis probe."""
    if get_voice(api_key, voice_id) is not None:
        return True
    return probe_voice(api_key, voice_id)


def ulaw_to_wav(ulaw_bytes: bytes, sample_rate: int = 8000) -> bytes:
    """Wrap raw mu-law bytes in a WAV container (format tag 7) so the
    telephony-quality sample from `pincer voice test` is playable as-is."""
    import struct

    data_size = len(ulaw_bytes)
    # Non-PCM fmt chunk (18 bytes incl. cbSize=0): WAVE_FORMAT_MULAW, mono,
    # 8000 Hz, 1 byte/sample.
    fmt_chunk = b"fmt " + struct.pack("<IHHIIHHH", 18, 7, 1, sample_rate, sample_rate, 1, 8, 0)
    fact_chunk = b"fact" + struct.pack("<II", 4, data_size)
    data_chunk = b"data" + struct.pack("<I", data_size) + ulaw_bytes
    riff_size = 4 + len(fmt_chunk) + len(fact_chunk) + len(data_chunk)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WAVE" + fmt_chunk + fact_chunk + data_chunk


# ── Startup validation cache ──────────────────────────────────────────────────
# Resolved voice IDs are validated once at startup; a definitively-bad ID is
# remembered so the ConversationRelay TwiML builder can fall back to
# Twilio's default voice (T4.5) and media_streams startup can fail loudly (T4.4).

_invalid_voice_ids: set[str] = set()
_verified_voice_ids: set[str] = set()
# Fingerprint of the credential the cached verdicts were established under. A
# voice ID means nothing on its own: "usable" is a fact about an ACCOUNT, so a
# verdict reached under one key must never be applied under another.
_cache_account: str = ""


def _account_fingerprint(settings: Any) -> str:
    """Stable, non-secret identifier for the ElevenLabs credential in use.

    A digest rather than the key itself: this lives in a process-global and
    must not turn a stack dump or a repr into a credential leak. Two keys on
    the same account fingerprint differently, which only costs a re-validation
    — the error that matters is reusing a verdict across accounts, never
    re-checking one unnecessarily.
    """
    try:
        secret = settings.elevenlabs_api_key.get_secret_value()
    except Exception:
        return ""
    secret = str(secret or "").strip()
    if not secret:
        return ""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]


def _adopt_account(account: str) -> None:
    """Point the cache at `account`, discarding verdicts from another one."""
    global _cache_account  # noqa: PLW0603
    if account == _cache_account:
        return
    if _cache_account and (_invalid_voice_ids or _verified_voice_ids):
        logger.info(
            "ElevenLabs credential changed — discarding %d cached voice verdict(s)",
            len(_invalid_voice_ids) + len(_verified_voice_ids),
        )
    _invalid_voice_ids.clear()
    _verified_voice_ids.clear()
    _cache_account = account


def is_voice_invalid(voice_id: str, settings: Any) -> bool:
    """Whether this voice is known-bad *for the credential now configured*.

    Deliberately pure: a verdict from another account is reported as "not
    known bad" rather than silently re-keying the cache on a read. The voice
    then gets used, and if it is bad on this account too the live 64111 path
    (`mark_voice_invalid`) re-establishes the verdict against the new
    credential on the first call.
    """
    if _account_fingerprint(settings) != _cache_account:
        return False
    return voice_id in _invalid_voice_ids


def mark_voice_invalid(voice_id: str, settings: Any) -> None:
    """Runtime discovery that a voice is unusable (e.g. Twilio 64111 while
    synthesizing on ConversationRelay) — subsequent TwiML falls back to
    Twilio's default voice for the language until the configuration changes."""
    _adopt_account(_account_fingerprint(settings))
    _invalid_voice_ids.add(voice_id)
    _verified_voice_ids.discard(voice_id)


def _reset_validation_cache_for_tests() -> None:
    global _cache_account  # noqa: PLW0603
    _invalid_voice_ids.clear()
    _verified_voice_ids.clear()
    _cache_account = ""


def configured_voice_ids(settings: Any) -> set[str]:
    """The distinct ElevenLabs voice IDs this deployment can resolve to."""
    ids = {
        str(getattr(settings, name, "") or "").strip()
        for name in (
            "elevenlabs_voice_id",
            "elevenlabs_voice_id_en",
            "elevenlabs_voice_id_de",
            "elevenlabs_voice_id_uk",
        )
    }
    ids.discard("")
    return ids


def uses_default_voice(settings: Any) -> bool:
    """Whether calls speak with our built-in default voice: media_streams with
    no voice configured. ConversationRelay leaves an unset voice to Twilio."""
    from pincer.voice.language import is_media_streams

    return is_media_streams(settings) and not configured_voice_ids(settings)


def voice_ids_in_use(settings: Any) -> set[str]:
    """The voice IDs calls can really use: the configured ones, or the built-in default."""
    from pincer.voice.language import ELEVENLABS_DEFAULT_VOICE_ID

    if uses_default_voice(settings):
        return {ELEVENLABS_DEFAULT_VOICE_ID}
    return configured_voice_ids(settings)


def substitute_voice_warning(settings: Any) -> str:
    """Names the call languages media_streams speaks with another language's
    voice, because only some languages have one configured. "" when none do."""
    from pincer.voice.language import is_media_streams, languages_without_voice

    if not is_media_streams(settings) or not configured_voice_ids(settings):
        return ""
    languages = ", ".join(languages_without_voice(settings))
    return f"No voice configured for {languages} calls: they use another language's voice" if languages else ""


def validate_voices_in_use(settings: Any) -> dict[str, str]:
    """Validate every voice ID in use against the account, once — including the
    built-in default when media_streams falls back to it.

    Returns {voice_id: problem} for IDs the account definitively does not
    have. Network failures are logged but do not condemn a voice (a flaky
    connection at startup must not disable a working configuration).
    """
    api_key = settings.elevenlabs_api_key.get_secret_value()
    ids = voice_ids_in_use(settings)
    if not api_key or not ids:
        return {}

    # Verdicts are per-account: a rotated key invalidates every one of them.
    _adopt_account(_account_fingerprint(settings))

    problems: dict[str, str] = {}
    for voice_id in sorted(ids - _verified_voice_ids - _invalid_voice_ids):
        try:
            info = get_voice(api_key, voice_id)
            if info is not None:
                _verified_voice_ids.add(voice_id)
                logger.info("ElevenLabs voice verified: %s (%s, %s)", info.name, voice_id, info.category)
            elif probe_voice(api_key, voice_id):
                _verified_voice_ids.add(voice_id)
                logger.info(
                    "ElevenLabs voice %s usable via synthesis probe (library/default voice, not in My Voices)",
                    voice_id,
                )
            else:
                _invalid_voice_ids.add(voice_id)
                logger.error("ElevenLabs voice %s is not usable by this account", voice_id)
        except VoiceLookupError as e:
            logger.warning("Could not verify ElevenLabs voice %s: %s", voice_id, e)
            continue
    problems.update({vid: "not usable by this ElevenLabs account" for vid in _invalid_voice_ids & ids})
    return problems


def voice_language_mismatches(settings: Any) -> dict[str, str]:
    """Languages whose configured voice is for a *different* language.

    ConversationRelay chooses its TTS voice by the call's language, and Twilio
    accepts only a voice that matches it. Hand it a mismatched pairing — a
    German voice on an `en-US` call — and Twilio does not raise an error or a
    debugger alert: it silently substitutes its own per-language default and
    the call goes out in a stock voice. Nothing else in the stack notices,
    because the voice is perfectly valid on our ElevenLabs account; only the
    pairing is wrong. Hence this check.

    Returns {language: description} for each mismatch, empty when fine.
    """
    from pincer.voice.language import elevenlabs_voice_for, supported_languages

    try:
        api_key = settings.elevenlabs_api_key.get_secret_value()
    except AttributeError:  # pragma: no cover — non-SecretStr test doubles
        api_key = str(getattr(settings, "elevenlabs_api_key", "") or "")
    if not api_key:
        return {}

    mismatches: dict[str, str] = {}
    for lang in supported_languages(settings):
        voice_id = elevenlabs_voice_for(settings, lang)
        if not voice_id:
            continue
        try:
            info = get_voice(api_key, voice_id)
        except VoiceLookupError as e:
            logger.warning("Could not check voice/language pairing for %s: %s", lang, e)
            continue
        if info is None or not info.primary_language:
            continue
        if info.primary_language != lang:
            mismatches[lang] = (
                f"{lang} calls use voice {voice_id} ({info.name}), which is a "
                f"{info.primary_language} voice — Twilio will silently replace it "
                f"with its default {lang} voice"
            )
    return mismatches
