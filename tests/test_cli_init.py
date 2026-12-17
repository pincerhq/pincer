"""`pincer init`: the settings encryption key the new `.env` gets."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pincer.cli.init import SETTINGS_KEY_ENV, settings_key_line
from pincer.config.runtime.crypto import decode_key

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _key_of(line: str | None) -> str:
    assert line is not None
    name, _, value = line.partition("=")
    assert name == SETTINGS_KEY_ENV
    return value


def test_a_mailbox_setup_gets_a_new_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SETTINGS_KEY_ENV, raising=False)
    key = _key_of(settings_key_line(tmp_path / ".env", needed=True))
    assert len(decode_key(key) or b"") == 32
    assert _key_of(settings_key_line(tmp_path / ".env", needed=True)) != key


def test_no_key_when_none_is_needed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SETTINGS_KEY_ENV, raising=False)
    assert settings_key_line(tmp_path / ".env", needed=False) is None


def test_an_exported_key_is_not_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SETTINGS_KEY_ENV, "exported-key")
    assert settings_key_line(tmp_path / ".env", needed=True) is None


def test_the_replaced_env_files_key_is_always_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Overwriting `.env` without its key would leave every stored secret unreadable."""
    monkeypatch.delenv(SETTINGS_KEY_ENV, raising=False)
    env = tmp_path / ".env"
    env.write_text(f"PINCER_LOG_LEVEL=INFO\n{SETTINGS_KEY_ENV}=the-old-key\n")
    assert settings_key_line(env, needed=False) == f"{SETTINGS_KEY_ENV}=the-old-key"
    assert settings_key_line(env, needed=True) == f"{SETTINGS_KEY_ENV}=the-old-key"


def test_a_key_in_the_parent_env_file_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The new `.env` overrides `../.env`: a key only there must be carried
    over, not replaced by a new one the stored secrets don't open with."""
    from pincer.config.main import Settings

    monkeypatch.delenv(SETTINGS_KEY_ENV, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", ("../.env", ".env"))
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (tmp_path / ".env").write_text(f"{SETTINGS_KEY_ENV}=the-parents-key\n")
    (app_dir / ".env").write_text("PINCER_LOG_LEVEL=INFO\n")  # the file being replaced, without a key

    assert settings_key_line(app_dir / ".env", needed=True) == f"{SETTINGS_KEY_ENV}=the-parents-key"
    assert settings_key_line(app_dir / ".env", needed=False) == f"{SETTINGS_KEY_ENV}=the-parents-key"
