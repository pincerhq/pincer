"""The settings registry: its fail-fast checks, and the tests that keep
`NAMESPACES` and the committed key list in step with the code."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import AliasChoices, Field, SecretBytes, SecretStr

import pincer
from pincer.config.runtime import APP, USER, Collection, RuntimeEntry, RuntimeSettings, SettingsSchemaError
from pincer.config.runtime.registry import NAMESPACES, build_registry, get_registry

KEYS_FILE = Path(__file__).parent / "fixtures" / "settings_keys.txt"


def _model(namespace: str, **fields: object) -> type[RuntimeSettings]:
    """A one-off app-scope model of `namespace` with `fields` (name=default)."""
    body = {"__annotations__": {name: type(default) for name, default in fields.items()}, **fields}
    name = f"M_{namespace.replace('.', '_')}"
    model: type[RuntimeSettings] = type(RuntimeSettings)(
        name, (RuntimeSettings,), body, namespace=namespace, scopes={APP}
    )
    return model


def _typed(namespace: str, **annotations: object) -> type[RuntimeSettings]:
    """Like `_model`, with each field's type given and None as its default."""
    body = {"__annotations__": annotations, **dict.fromkeys(annotations)}
    model: type[RuntimeSettings] = type(RuntimeSettings)(
        f"T_{namespace.replace('.', '_')}", (RuntimeSettings,), body, namespace=namespace, scopes={APP}
    )
    return model


# ── at class definition ──────────────────────────────────────────────


@pytest.mark.parametrize("namespace", ["email", "Tools.email", "tools..email", "tools.1email", "tools.e-mail"])
def test_a_badly_formed_namespace_is_refused(namespace: str) -> None:
    with pytest.raises(SettingsSchemaError, match="namespace"):
        _model(namespace, value="")


def test_unknown_scopes_are_refused() -> None:
    with pytest.raises(SettingsSchemaError, match="scopes"):

        class Bad(RuntimeSettings, namespace="tools.bad", scopes={"admin"}):
            value: str = ""


def test_only_a_settings_model_has_a_namespace() -> None:
    with pytest.raises(SettingsSchemaError, match="namespace"):

        class Bad(RuntimeEntry, namespace="tools.bad"):
            value: str = ""


# ── when the registry is built ───────────────────────────────────────


def test_a_namespace_claimed_twice() -> None:
    with pytest.raises(SettingsSchemaError, match="claimed by both"):
        build_registry([_model("tools.twice", a=""), _model("tools.twice", b="")])


def test_an_unknown_top_level_name() -> None:
    with pytest.raises(SettingsSchemaError, match="starts with one of"):
        build_registry([_model("services.mail", a="")])


def test_nested_namespaces() -> None:
    with pytest.raises(SettingsSchemaError, match="nests inside"):
        build_registry([_model("tools.email", a=""), _model("tools.email.smtp", b="")])


def test_a_field_with_no_scope() -> None:
    class NoScope(RuntimeSettings, namespace="tools.noscope"):
        value: str = ""

    with pytest.raises(SettingsSchemaError, match="no scope"):
        build_registry([NoScope])


def test_a_field_with_no_default() -> None:
    class Required(RuntimeSettings, namespace="tools.required", scopes={APP}):
        value: str

    with pytest.raises(SettingsSchemaError, match="default"):
        build_registry([Required])


def test_an_env_var_claimed_by_two_fields() -> None:
    class First(RuntimeSettings, namespace="tools.first", scopes={APP}):
        host: str = Field(default="", validation_alias=AliasChoices("host", "PINCER_SHARED_HOST"))

    class Second(RuntimeSettings, namespace="tools.second", scopes={APP}):
        host: str = Field(default="", validation_alias=AliasChoices("host", "PINCER_SHARED_HOST"))

    with pytest.raises(SettingsSchemaError, match="claimed by both"):
        build_registry([First, Second])


def test_an_env_var_claimed_by_a_level1_setting() -> None:
    class Clash(RuntimeSettings, namespace="tools.clash", scopes={APP}):
        host: str = Field(default="", validation_alias=AliasChoices("host", "PINCER_DEFAULT_USER_ID"))

    with pytest.raises(SettingsSchemaError, match="level-1"):
        build_registry([Clash])


def test_a_user_only_field_has_no_env_var() -> None:
    class UserAlias(RuntimeSettings, namespace="tools.useralias", scopes={USER}):
        username: str = Field(default="", validation_alias=AliasChoices("username", "PINCER_USERNAME_FOR_ALL"))

    with pytest.raises(SettingsSchemaError, match="app scope"):
        build_registry([UserAlias])


def test_an_invalid_env_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PINCER_TOOLS__ENVPORT__PORT", "not-a-port")

    class EnvPort(RuntimeSettings, namespace="tools.envport", scopes={APP}):
        port: int = 993

    with pytest.raises(SettingsSchemaError, match="PINCER_TOOLS__ENVPORT__PORT"):
        build_registry([EnvPort])


def test_a_malformed_collection() -> None:
    class Entry(RuntimeEntry, scopes={USER}):
        value: str = ""

    class BadIds(RuntimeSettings, namespace="tools.badids", scopes={APP}):
        items: Annotated[dict[str, Entry], Collection(ids={"Primary"}, max_entries=1)] = {}

    class NotADict(RuntimeSettings, namespace="tools.notadict", scopes={APP}):
        items: Annotated[list[Entry], Collection(ids={"primary"}, max_entries=1)] = []

    with pytest.raises(SettingsSchemaError, match="entry ids"):
        build_registry([BadIds])
    with pytest.raises(SettingsSchemaError, match="dict"):
        build_registry([NotADict])
    with pytest.raises(SettingsSchemaError, match="default"):
        Collection(ids={"a", "b"}, max_entries=1)


def test_renamed_keys_must_lead_from_an_old_key_to_a_registered_one() -> None:
    model = _model("tools.renames", host="")
    build_registry([model], {"tools.renames.server": "tools.renames.host"})
    with pytest.raises(SettingsSchemaError, match="still a registered key"):
        build_registry([model], {"tools.renames.host": "tools.renames.host"})
    with pytest.raises(SettingsSchemaError, match="not a registered key"):
        build_registry([model], {"tools.renames.server": "tools.renames.hostname"})


def test_env_names_and_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PINCER_OLD_DEMO_HOST", "legacy.example.com")

    class Aliased(RuntimeSettings, namespace="tools.aliased", scopes={APP, USER}):
        host: str = Field(default="", validation_alias=AliasChoices("host", "PINCER_OLD_DEMO_HOST"))

    spec = build_registry([Aliased]).by_key["tools.aliased.host"]
    assert spec.env_names == ("PINCER_TOOLS__ALIASED__HOST", "PINCER_OLD_DEMO_HOST")
    assert (spec.env_set, spec.env_value) == (True, "legacy.example.com")


def test_an_exported_alias_beats_the_canonical_name_in_a_dotenv_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from pincer.config.main import Settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", (".env",))  # conftest turns dotenv off
    (tmp_path / ".env").write_text("PINCER_TOOLS__ALIASED__HOST=from-file.example.com\n")
    monkeypatch.delenv("PINCER_TOOLS__ALIASED__HOST", raising=False)
    monkeypatch.setenv("PINCER_OLD_DEMO_HOST", "exported.example.com")

    class Aliased(RuntimeSettings, namespace="tools.aliased", scopes={APP}):
        host: str = Field(default="", validation_alias=AliasChoices("host", "PINCER_OLD_DEMO_HOST"))

    spec = build_registry([Aliased]).by_key["tools.aliased.host"]
    assert (spec.env_set, spec.env_value) == (True, "exported.example.com")

    monkeypatch.delenv("PINCER_OLD_DEMO_HOST")
    spec = build_registry([Aliased]).by_key["tools.aliased.host"]
    assert spec.env_value == "from-file.example.com"


@pytest.mark.parametrize("annotation", [dict[str, SecretStr], list[SecretStr], SecretStr | int, SecretBytes], ids=str)
def test_a_secret_is_a_whole_field(annotation: object) -> None:
    """`model_dump(mode="json")` masks a SecretStr nested in another type: the
    stored value would be "**********", so such a field is refused."""
    model = _typed("tools.nestedsecret", keys=annotation)
    with pytest.raises(SettingsSchemaError, match="a secret field is SecretStr"):
        build_registry([model])


def test_an_optional_secret_is_a_secret() -> None:
    model = _typed("tools.optsecret", password=SecretStr | None)
    assert build_registry([model]).by_key["tools.optsecret.password"].secret


def test_the_shipped_registry_builds() -> None:
    get_registry()


# ── code and registry in step ────────────────────────────────────────


def _settings_subclasses() -> set[type[RuntimeSettings]]:
    """Import every `settings.py` under src/pincer and collect the models."""
    root = Path(pincer.__file__).parent
    for path in root.rglob("settings.py"):
        importlib.import_module(".".join(("pincer", *path.relative_to(root).with_suffix("").parts)))

    found: set[type[RuntimeSettings]] = set()
    pending: list[type[RuntimeSettings]] = [RuntimeSettings]
    while pending:
        for sub in pending.pop().__subclasses__():
            pending.append(sub)
            if sub.__module__.startswith("pincer.") and sub.settings_namespace:
                found.add(sub)
    return found


def test_every_settings_model_in_src_is_registered() -> None:
    forgotten = _settings_subclasses() - set(NAMESPACES)
    assert not forgotten, f"add to NAMESPACES in pincer/config/runtime/registry.py: {sorted(map(str, forgotten))}"


def test_registered_keys_match_the_committed_list() -> None:
    """A key or env var name is part of the settings contract: changing one
    needs this list updated, and a `RENAMED` entry plus a data migration."""
    committed = [line for line in KEYS_FILE.read_text().splitlines() if line and not line.startswith("#")]
    assert get_registry().key_lines() == committed


def test_pincer_run_refuses_a_broken_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    import typer

    from pincer.cli.run import _refuse_broken_runtime_settings
    from pincer.config.runtime import registry

    def broken() -> registry.Registry:
        raise SettingsSchemaError("tools.x: claimed by both A and B")

    monkeypatch.setattr(registry, "_built", broken)
    with pytest.raises(typer.Exit):
        _refuse_broken_runtime_settings()
