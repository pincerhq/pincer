"""Which settings namespaces exist, and everything known about their fields.

`NAMESPACES` is the one place a namespace is turned on; defining a
`RuntimeSettings` class does not register it, so whether a namespace exists
never depends on which modules a process happened to import. The registry is
built once per process from that list (`get_registry()`), and the build
refuses a broken schema, which stops startup.
"""

from __future__ import annotations

import json
import os
import types
import typing
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, get_args, get_origin

from pydantic import AliasChoices, SecretBytes, SecretStr, ValidationError

from pincer.config.runtime.model import (
    APP,
    SEGMENT,
    Collection,
    RuntimeEntry,
    RuntimeSettings,
    Scope,
    ScopeMarker,
    SettingsSchemaError,
)

if typing.TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from pydantic.fields import FieldInfo


@lru_cache(maxsize=1)
def _namespaces() -> tuple[type[RuntimeSettings], ...]:
    """Every namespace Pincer has. Adding one here is what turns it on.

    Read as `NAMESPACES`. A function, not a module-level tuple: each
    `settings.py` imports `pincer.config.runtime`, so the models can only be
    imported once this package has loaded.
    """
    from pincer.services.mail.settings import SystemMailSettings
    from pincer.tools.builtin.email_tools.settings import EmailSettings

    return (SystemMailSettings, EmailSettings)


def __getattr__(name: str) -> Any:
    if name == "NAMESPACES":
        return _namespaces()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


#: The only first segments a namespace may have. Adding one is a deliberate
#: change to this list.
TOP_LEVEL: frozenset[str] = frozenset({"system", "integrations", "channels", "tools"})

#: Stored keys that were renamed: old key → new key (a collection entry's key
#: with its id, e.g. `tools.email.accounts.primary.user`). A data migration
#: applies it with `pincer.db.migration_helpers.rename_settings`, so stored
#: overrides are not lost; the old env var names stay as aliases. The registry
#: refuses an old key that is still registered or a new key that is not, and
#: `pincer doctor` names stored old keys a migration has not renamed yet.
RENAMED: dict[str, str] = {}

ENV_PREFIX = "PINCER_"


@dataclass(frozen=True)
class FieldSpec:
    """One field of a namespace or of a collection's entries.

    `key` is the stored key (`tools.email.smtp_host`); for an entry's field it
    is a pattern with `*` for the entry id (`tools.email.accounts.*.username`),
    and `fallback` names the namespace-level key it falls back to, if any.
    """

    key: str
    name: str
    owner: type[RuntimeEntry]
    scopes: frozenset[Scope]
    secret: bool
    default: Any
    env_names: tuple[str, ...] = ()
    #: The value from the env, read once when the registry was built; None
    #: when no env var is set. Already validated.
    env_value: Any = None
    env_set: bool = False
    fallback: str | None = None

    def validate(self, value: Any) -> Any:
        """The value as the field holds it, or `ValueError` saying why not."""
        try:
            model = self.owner.model_validate({self.name: value})
        except ValidationError as e:
            raise ValueError("; ".join(err["msg"] for err in e.errors())) from e
        return getattr(model, self.name)

    def to_json(self, value: Any) -> Any:
        """A validated value as it is stored: JSON-ready (not for secrets)."""
        return self.owner.model_construct(**{self.name: value}).model_dump(mode="json", include={self.name})[self.name]


@dataclass(frozen=True)
class CollectionSpec:
    """A namespace field that holds keyed entries of an entry model."""

    namespace: str
    name: str
    entry: type[RuntimeEntry]
    collection: Collection
    fields: dict[str, FieldSpec]

    @property
    def prefix(self) -> str:
        return f"{self.namespace}.{self.name}."

    def entry_key(self, entry_id: str, field_name: str) -> str:
        return f"{self.prefix}{entry_id}.{field_name}"

    def split(self, key: str) -> tuple[str, str] | None:
        """(entry id, field) of one of this collection's stored keys, for an
        allowed id and a known field; None for any other key."""
        if not key.startswith(self.prefix):
            return None
        parts = key[len(self.prefix) :].split(".")
        if len(parts) != 2 or parts[0] not in self.collection.ids or parts[1] not in self.fields:
            return None
        return parts[0], parts[1]


@dataclass(frozen=True)
class NamespaceSpec:
    namespace: str
    model: type[RuntimeSettings]
    #: Where the model is defined, so a key leads to its code.
    module: str
    fields: dict[str, FieldSpec]
    collections: dict[str, CollectionSpec]

    def scopes(self) -> frozenset[Scope]:
        """Every scope at least one field of the namespace allows."""
        every = [f.scopes for f in self.fields.values()]
        every += [f.scopes for c in self.collections.values() for f in c.fields.values()]
        return frozenset().union(*every)


@dataclass(frozen=True)
class Registry:
    by_namespace: dict[str, NamespaceSpec] = field(default_factory=dict)
    by_key: dict[str, FieldSpec] = field(default_factory=dict)
    by_pattern: dict[str, FieldSpec] = field(default_factory=dict)
    #: Old stored key → new one, checked against the schema (see `RENAMED`).
    renamed: dict[str, str] = field(default_factory=dict)

    def namespace(self, model: type[RuntimeSettings]) -> NamespaceSpec | None:
        spec = self.by_namespace.get(model.settings_namespace)
        return spec if spec is not None and spec.model is model else None

    def collection_for(self, entry: type[RuntimeEntry]) -> tuple[NamespaceSpec, CollectionSpec] | None:
        """The registered collection whose entries are `entry`, if exactly one."""
        found = [
            (ns, coll) for ns in self.by_namespace.values() for coll in ns.collections.values() if coll.entry is entry
        ]
        return found[0] if len(found) == 1 else None

    def lookup(self, key: str) -> FieldSpec | None:
        """The field a stored key belongs to; None for an unregistered key or
        an entry id its collection does not allow."""
        if (spec := self.by_key.get(key)) is not None:
            return spec
        for ns in self.by_namespace.values():
            for coll in ns.collections.values():
                if (found := coll.split(key)) is not None:
                    return coll.fields[found[1]]
        return None

    def entry_of(self, key: str) -> tuple[CollectionSpec, str] | None:
        """The collection and entry id a stored key belongs to, if it is an
        allowed entry's field."""
        for ns in self.by_namespace.values():
            for coll in ns.collections.values():
                if (found := coll.split(key)) is not None:
                    return coll, found[0]
        return None

    def group_of(self, key: str) -> str:
        """What a stored key moves with on an identity merge: its collection
        entry (`tools.email.accounts.primary`), else its namespace, else itself."""
        if (entry := self.entry_of(key)) is not None:
            return entry[0].prefix + entry[1]
        return next((ns.namespace for ns in self.by_namespace.values() if key.startswith(ns.namespace + ".")), key)

    def key_lines(self) -> list[str]:
        """Every registered key with its env var names, one per line, sorted:
        the committed list in `tests/fixtures/settings_keys.txt`."""
        specs = [*self.by_key.values(), *self.by_pattern.values()]
        return sorted(f"{s.key} {','.join(s.env_names)}".rstrip() for s in specs)


# ── building ─────────────────────────────────────────────────────────


def _is_secret(annotation: Any) -> bool:
    """A secret field is `SecretStr`, or `SecretStr | None`."""
    if annotation is SecretStr:
        return True
    if get_origin(annotation) in (typing.Union, types.UnionType):
        return {arg for arg in get_args(annotation) if arg is not type(None)} == {SecretStr}
    return False


def _mentions_secret(annotation: Any) -> bool:
    """`SecretStr` or `SecretBytes` anywhere in the type (`dict[str, SecretStr]`,
    `SecretStr | int`, …)."""
    if annotation in (SecretStr, SecretBytes):
        return True
    return any(_mentions_secret(arg) for arg in get_args(annotation))


def _marker(info: FieldInfo, kind: type[Any]) -> Any:
    return next((m for m in info.metadata if isinstance(m, kind)), None)


def _alias_names(info: FieldInfo) -> tuple[str, ...]:
    """The extra env var names of a field: its `validation_alias` names that
    start with `PINCER_` (the field's own name stays a valid input key)."""
    alias = info.validation_alias
    names = [alias] if isinstance(alias, str) else alias.choices if isinstance(alias, AliasChoices) else []
    return tuple(n.upper() for n in names if isinstance(n, str) and n.upper().startswith(ENV_PREFIX))


def _read_env(names: Sequence[str]) -> tuple[bool, str | None, str | None]:
    """(found, the name found, its raw value): every name in the environment
    first, so an exported alias beats the canonical name written in a file;
    then the `.env` files in Settings' precedence (`.env` over `../.env`),
    any name in a file beating every name in the files below it. Empty
    values count as unset."""
    from dotenv import dotenv_values

    from pincer.config.legacy_env import env_file_paths

    exported = {key.upper(): value for key, value in os.environ.items() if value.strip()}
    for name in names:
        if (value := exported.get(name.upper())) is not None:
            return True, name, value
    for path in env_file_paths():
        in_file = {key.upper(): value for key, value in dotenv_values(path).items() if value and value.strip()}
        for name in names:
            if (value := in_file.get(name.upper())) is not None:
                return True, name, value
    return False, None, None


def _env_value(spec: FieldSpec, name: str, raw: str) -> Any:
    try:
        return spec.validate(raw)
    except ValueError:
        try:
            return spec.validate(json.loads(raw))
        except (ValueError, TypeError):
            pass
        raise SettingsSchemaError(f"{name}: not a valid value for {spec.key}") from None


def _field_spec(
    key: str, name: str, owner: type[RuntimeEntry], info: FieldInfo, *, env_base: str | None, fallback: str | None
) -> FieldSpec:
    if info.is_required():
        raise SettingsSchemaError(f"{key}: every runtime setting needs a default")
    marker = _marker(info, ScopeMarker)
    scopes = marker.scopes if marker is not None else owner.settings_scopes
    if not scopes:
        raise SettingsSchemaError(f"{key}: the field has no scope; give the model `scopes=` or mark it")
    secret = _is_secret(info.annotation)
    if not secret and _mentions_secret(info.annotation):
        # Only a whole secret field is sealed; elsewhere `model_dump(mode="json")`
        # would store the mask ("**********") and lose the value.
        raise SettingsSchemaError(
            f"{key}: a secret field is SecretStr or SecretStr | None; split {info.annotation} into such fields"
        )
    env_names: tuple[str, ...] = ()
    if APP in scopes and env_base is not None:
        env_names = (f"{env_base}__{name}".upper(), *_alias_names(info))
    elif _alias_names(info):
        raise SettingsSchemaError(f"{key}: only a field that allows the app scope may have env var names")
    spec = FieldSpec(
        key=key,
        name=name,
        owner=owner,
        scopes=scopes,
        secret=secret,
        default=info.get_default(call_default_factory=True),
        env_names=env_names,
        fallback=fallback,
    )
    found, env_name, raw = _read_env(env_names)
    if found and env_name is not None and raw is not None:
        return replace(spec, env_value=_env_value(spec, env_name, raw), env_set=True)
    return spec


def _namespace_spec(model: type[RuntimeSettings]) -> NamespaceSpec:
    namespace = model.settings_namespace
    if not namespace:
        raise SettingsSchemaError(f"{model.__name__}: a registered model needs `namespace=`")
    if namespace.split(".")[0] not in TOP_LEVEL:
        raise SettingsSchemaError(
            f"{namespace}: a namespace starts with one of {sorted(TOP_LEVEL)}; adding another is a deliberate "
            "change to TOP_LEVEL"
        )
    env_base = ENV_PREFIX + namespace.replace(".", "__")
    fields: dict[str, FieldSpec] = {}
    collections: dict[str, CollectionSpec] = {}
    for name, info in model.model_fields.items():
        coll = _marker(info, Collection)
        if coll is None:
            fields[name] = _field_spec(f"{namespace}.{name}", name, model, info, env_base=env_base, fallback=None)
            continue
        args = get_args(info.annotation)
        entry = args[1] if get_origin(info.annotation) is dict and len(args) == 2 else None
        if (
            args[:1] != (str,)
            or not isinstance(entry, type)
            or not issubclass(entry, RuntimeEntry)
            or issubclass(entry, RuntimeSettings)
        ):
            raise SettingsSchemaError(f"{namespace}.{name}: a Collection is a dict[str, <RuntimeEntry model>]")
        if bad := [i for i in coll.ids if not SEGMENT.fullmatch(i)]:
            raise SettingsSchemaError(f"{namespace}.{name}: entry ids {bad} must match [a-z][a-z0-9_]*")
        if coll.max_entries < 1:
            raise SettingsSchemaError(f"{namespace}.{name}: max_entries must be at least 1")
        entry_fields: dict[str, FieldSpec] = {}
        for entry_name, entry_info in entry.model_fields.items():
            if _marker(entry_info, Collection) is not None:
                raise SettingsSchemaError(f"{namespace}.{name}.{entry_name}: collections do not nest")
            # An entry's field has no env var: the entry ids are data, not
            # code, and a server default belongs on the namespace-level field.
            entry_fields[entry_name] = _field_spec(
                f"{namespace}.{name}.*.{entry_name}",
                entry_name,
                entry,
                entry_info,
                env_base=None,
                fallback=f"{namespace}.{entry_name}" if entry_name in model.model_fields else None,
            )
        collections[name] = CollectionSpec(namespace, name, entry, coll, entry_fields)
    for name, coll_spec in collections.items():
        for entry_name, spec in coll_spec.fields.items():
            if spec.fallback is not None and spec.fallback.rsplit(".", 1)[1] in collections:
                raise SettingsSchemaError(f"{namespace}.{name}.*.{entry_name}: cannot fall back to a collection")
    return NamespaceSpec(namespace, model, model.__module__, fields, collections)


def _level1_env_names() -> set[str]:
    from pincer.config.main import Settings

    names: set[str] = set()
    for name, info in Settings.model_fields.items():
        aliases = _alias_names(info)
        names.update(aliases or (f"{ENV_PREFIX}{name}".upper(),))
    return names


def build_registry(models: Sequence[type[RuntimeSettings]], renamed: dict[str, str] | None = None) -> Registry:
    """Index `models` (and the `renamed` map, default `RENAMED`), refusing a
    broken schema with `SettingsSchemaError`."""
    by_namespace: dict[str, NamespaceSpec] = {}
    for model in models:
        spec = _namespace_spec(model)
        if spec.namespace in by_namespace:
            raise SettingsSchemaError(
                f"{spec.namespace}: claimed by both {by_namespace[spec.namespace].model.__qualname__} "
                f"and {model.__qualname__}"
            )
        by_namespace[spec.namespace] = spec

    names = sorted(by_namespace)
    for outer in names:
        for inner in names:
            if inner != outer and inner.startswith(outer + "."):
                raise SettingsSchemaError(f"{inner} nests inside {outer}: a key must belong to one namespace")

    by_key: dict[str, FieldSpec] = {}
    by_pattern: dict[str, FieldSpec] = {}
    env_owner: dict[str, str] = {}
    level1 = _level1_env_names()
    for ns in by_namespace.values():
        specs = [*ns.fields.values(), *(f for c in ns.collections.values() for f in c.fields.values())]
        for field_spec in specs:
            key = field_spec.key
            (by_pattern if "*" in key else by_key)[key] = field_spec
            for env_name in field_spec.env_names:
                if env_name in level1:
                    raise SettingsSchemaError(f"{env_name}: claimed by {key} and by a level-1 Settings field")
                if env_name in env_owner:
                    raise SettingsSchemaError(f"{env_name}: claimed by both {env_owner[env_name]} and {key}")
                env_owner[env_name] = key
    registry = Registry(by_namespace, by_key, by_pattern)
    renames = dict(RENAMED if renamed is None else renamed)
    for old, new in renames.items():
        if registry.lookup(old) is not None:
            raise SettingsSchemaError(f"RENAMED: {old} is still a registered key")
        if registry.lookup(new) is None:
            raise SettingsSchemaError(f"RENAMED: {old} is renamed to {new}, which is not a registered key")
    return replace(registry, renamed=renames)


@lru_cache(maxsize=1)
def _built() -> Registry:
    return build_registry(_namespaces())


_override: Registry | None = None


def get_registry() -> Registry:
    """The registry of `NAMESPACES`, built once per process."""
    return _override if _override is not None else _built()


@contextmanager
def override_registry(
    models: Sequence[type[RuntimeSettings]], renamed: dict[str, str] | None = None
) -> Iterator[Registry]:
    """For tests: use a registry of `models` (and `renamed`) instead of `NAMESPACES`."""
    global _override
    previous, _override = _override, build_registry(models, renamed or {})
    try:
        yield _override
    finally:
        _override = previous
