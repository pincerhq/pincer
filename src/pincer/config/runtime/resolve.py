"""How runtime settings resolve and change, as pure functions over stored
rows: no database access here (that is `pincer.services.settings`, which
loads the rows, calls these and writes the result)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

import structlog
from pydantic import SecretStr

from pincer.config.runtime import crypto
from pincer.config.runtime.model import (
    APP,
    USER,
    RuntimeEntry,
    RuntimeSettings,
    Scope,
    SettingsError,
    UnknownNamespaceError,
)
from pincer.config.runtime.registry import get_registry

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pincer.config.runtime.registry import CollectionSpec, FieldSpec, NamespaceSpec

logger = structlog.get_logger(__name__)

Source = Literal["default", "env", "app", "user"]
_ABSENT = object()


class StoredRow(Protocol):
    """What resolution reads of a `pincer_settings` row."""

    id: str
    profile_id: str | None
    key: str
    value: Any
    secret: str | None
    key_version: int | None


# ── lookup ───────────────────────────────────────────────────────────


def namespace_spec(model: type[RuntimeSettings]) -> NamespaceSpec:
    spec = get_registry().namespace(model)
    if spec is None:
        raise UnknownNamespaceError(f"{model.__qualname__} is not a registered settings namespace")
    return spec


def namespace_named(name: str) -> type[RuntimeSettings]:
    """The model registered under `name`; `UnknownNamespaceError` otherwise."""
    spec = get_registry().by_namespace.get(name)
    if spec is None:
        raise UnknownNamespaceError(name)
    return spec.model


def collection_for(entry: type[RuntimeEntry]) -> tuple[NamespaceSpec, CollectionSpec]:
    found = get_registry().collection_for(entry)
    if found is None:
        raise UnknownNamespaceError(f"{entry.__qualname__} is not the entry model of one registered collection")
    return found


# ── resolution ───────────────────────────────────────────────────────


@dataclass
class Layers[R: StoredRow]:
    """One namespace's stored rows, by scope and key, typed as the caller's
    rows (the service's are `RuntimeSetting`). For the app view the user
    layer is empty."""

    app: dict[str, R] = field(default_factory=dict)
    user: dict[str, R] = field(default_factory=dict)

    @classmethod
    def of(cls, rows: Iterable[R]) -> Layers[R]:
        layers: Layers[R] = cls()
        for row in rows:
            (layers.app if row.profile_id is None else layers.user)[row.key] = row
        return layers

    def layer(self, scope: Scope) -> dict[str, R]:
        return self.user if scope == USER else self.app

    def keys_by_scope(self) -> dict[Scope, Iterable[str]]:
        return {APP: self.app.keys(), USER: self.user.keys()}


def entry_ids(coll: CollectionSpec, keys_by_scope: dict[Scope, Iterable[str]]) -> set[str]:
    """The entries that exist: allowed ids with a stored key in a scope the
    key's field allows. Orphan ids and fields count for nothing."""
    found: set[str] = set()
    for scope, keys in keys_by_scope.items():
        for key in keys:
            split = coll.split(key)
            if split is not None and scope in coll.fields[split[1]].scopes:
                found.add(split[0])
    return found


def _decode(spec: FieldSpec, row: StoredRow) -> Any:
    """A stored row's value, or `_ABSENT` when it cannot be used (a secret
    that does not open, a value the field no longer accepts)."""
    if spec.secret:
        if row.secret is None:
            return _ABSENT
        plain = crypto.open_sealed(crypto.Sealed(row.secret, row.key_version or 0), row_id=row.id)
        if plain is None:
            logger.warning("settings_secret_unreadable", key=row.key)
            return _ABSENT
        return SecretStr(plain)
    try:
        return spec.validate(row.value)
    except ValueError:
        logger.warning("settings_stored_value_invalid", key=row.key)
        return _ABSENT


@dataclass
class Resolved:
    """One namespace resolved for one view (the app's, or an identity's), from
    rows loaded once: its model, each field's source, what is missing."""

    ns: NamespaceSpec
    layers: Layers[Any]

    def _resolve(self, spec: FieldSpec, key: str, skip: frozenset[Scope] = frozenset()) -> tuple[Any, Source]:
        """user row → app row → (an entry field: its namespace-level field) → env → default.
        Rows of the scopes in `skip` are passed over: what the field inherits."""
        for scope in (USER, APP):
            if scope in skip:
                continue
            row = self.layers.layer(scope).get(key)
            if scope in spec.scopes and row is not None and (value := _decode(spec, row)) is not _ABSENT:
                return value, scope
        if spec.fallback is not None:
            return self._resolve(self.ns.fields[spec.fallback.rsplit(".", 1)[1]], spec.fallback, skip)
        if spec.env_set:
            return spec.env_value, "env"
        return spec.default, "default"

    def ids(self, coll: CollectionSpec) -> list[str]:
        return sorted(entry_ids(coll, self.layers.keys_by_scope()))

    def _entry_values(self, coll: CollectionSpec, entry_id: str) -> dict[str, tuple[Any, Source]]:
        return {name: self._resolve(spec, coll.entry_key(entry_id, name)) for name, spec in coll.fields.items()}

    def entry(self, coll: CollectionSpec, entry_id: str) -> RuntimeEntry:
        """One entry with its fallbacks, whether it exists yet or not."""
        values = self._entry_values(coll, entry_id)
        return coll.entry.model_validate({name: value for name, (value, _) in values.items()})

    def model(self) -> RuntimeSettings:
        values: dict[str, Any] = {name: self._resolve(spec, spec.key)[0] for name, spec in self.ns.fields.items()}
        for name, coll in self.ns.collections.items():
            values[name] = {entry_id: self.entry(coll, entry_id) for entry_id in self.ids(coll)}
        return self.ns.model.model_validate(values)

    def explain(self, scope: Scope | None = None) -> dict[str, Any]:
        """Each field's value and source; a secret's value is `{"set": bool}`.
        Collections list the entries that exist. With `scope`, only the fields
        that scope may set, as `schema(scope)` shows: an identity does not see
        the values (or env-derived sources) of app-only fields."""

        def shown(spec: FieldSpec) -> bool:
            return scope is None or scope in spec.scopes

        out: dict[str, Any] = {}
        for name, spec in self.ns.fields.items():
            if shown(spec):
                value, source = self._resolve(spec, spec.key)
                out[name] = {"value": _shown(spec, value), "source": source}
        for name, coll in self.ns.collections.items():
            if not any(shown(spec) for spec in coll.fields.values()):
                continue
            out[name] = {
                entry_id: {
                    field: {"value": _shown(coll.fields[field], value), "source": source}
                    for field, (value, source) in self._entry_values(coll, entry_id).items()
                    if shown(coll.fields[field])
                }
                for entry_id in self.ids(coll)
            }
        return out

    def inherited(self, scope: Scope) -> dict[str, Any]:
        """What each field of the `scope` view would be without that scope's
        own rows, the way `explain(scope)` nests it: the value a reset falls
        back to. An app field inherits its env var or default; a user field
        also the app value. Collections list their entries and, whether it
        exists yet or not, the default entry, so a client can show what a new
        entry starts from."""
        skip = frozenset({USER}) if scope == USER else frozenset({USER, APP})
        out: dict[str, Any] = {}
        for name, spec in self.ns.fields.items():
            if scope in spec.scopes:
                value, source = self._resolve(spec, spec.key, skip)
                out[name] = {"value": _shown(spec, value), "source": source}
        for name, coll in self.ns.collections.items():
            fields = {field: spec for field, spec in coll.fields.items() if scope in spec.scopes}
            if not fields:
                continue
            default = coll.collection.default
            ids = sorted({*self.ids(coll), *([default] if default is not None else [])})
            out[name] = {
                entry_id: {
                    field: {"value": _shown(spec, value), "source": source}
                    for field, spec in fields.items()
                    for value, source in [self._resolve(spec, coll.entry_key(entry_id, field), skip)]
                }
                for entry_id in ids
            }
        return out

    def missing(self) -> list[str]:
        """The namespace's own `missing()`, then each existing entry's, as
        `<collection>.<id>.<field>`. Whether an entry must exist at all is the
        namespace's own rule; a tool that needs one takes the entry model."""
        model = self.model()
        needed = list(model.missing())
        for name in self.ns.collections:
            for entry_id, entry in getattr(model, name).items():
                needed += [f"{name}.{entry_id}.{field}" for field in entry.missing()]
        return needed


def _shown(spec: FieldSpec, value: Any) -> Any:
    """A value as the API shows it: a secret only says whether it is set."""
    if spec.secret:
        return {"set": isinstance(value, SecretStr) and bool(value.get_secret_value())}
    return spec.to_json(value)


# ── changes ──────────────────────────────────────────────────────────


def flatten(model: type[RuntimeSettings], nested: dict[str, Any], scope: Scope) -> dict[str, Any]:
    """A nested change, as the API sends it, as the keys `update` takes:
    `{"accounts": {"primary": {"username": "x"}}}` → `{"accounts.primary.username": "x"}`.
    An entry set to `None` resets each of its fields `scope` may set; the
    others are inherited, not the caller's to reset."""
    ns = namespace_spec(model)
    flat: dict[str, Any] = {}
    for name, value in nested.items():
        coll = ns.collections.get(name)
        if coll is None or not isinstance(value, dict):
            flat[name] = value
            continue
        for entry_id, fields in value.items():
            if fields is None:
                flat.update(
                    {f"{name}.{entry_id}.{field}": None for field, spec in coll.fields.items() if scope in spec.scopes}
                )
            elif isinstance(fields, dict):
                flat.update({f"{name}.{entry_id}.{field}": v for field, v in fields.items()})
            else:
                flat[f"{name}.{entry_id}"] = fields
    return flat


def _field_for(ns: NamespaceSpec, rel: str) -> tuple[FieldSpec | None, str]:
    """(the field a relative key names, or None) and why not, if None."""
    if rel in ns.fields:
        return ns.fields[rel], ""
    parts = rel.split(".")
    coll = ns.collections.get(parts[0])
    if coll is None:
        return None, "unknown field"
    if len(parts) != 3:
        return None, f"set a field of an entry: {parts[0]}.<id>.<field>"
    if parts[1] not in coll.collection.ids:
        return None, f"entry id not allowed (allowed: {', '.join(sorted(coll.collection.ids))})"
    spec = coll.fields.get(parts[2])
    return (spec, "") if spec is not None else (None, "unknown field")


def plan_changes(ns: NamespaceSpec, scope: Scope, changes: dict[str, Any]) -> dict[str, tuple[FieldSpec, Any]]:
    """Each change as (its field, its validated value; None to reset), keyed
    by full key. Every key is checked against its scopes and every value
    validated first; any refusal raises `SettingsError` naming each key.

    An empty secret (`""`) leaves the stored one as it is: the API never
    returns a secret, so a form that sends every field sends `""` for an
    untouched password. `None` is how a secret is reset."""
    errors: dict[str, str] = {}
    planned: dict[str, tuple[FieldSpec, Any]] = {}
    for rel, value in changes.items():
        spec, why = _field_for(ns, rel)
        if spec is None:
            errors[rel] = why
        elif scope not in spec.scopes:
            errors[rel] = f"cannot be set in the {scope} scope"
        elif value is None:
            planned[f"{ns.namespace}.{rel}"] = (spec, None)
        elif spec.secret and _empty_secret(value):
            continue
        else:
            try:
                planned[f"{ns.namespace}.{rel}"] = (spec, spec.validate(value))
            except ValueError as e:
                errors[rel] = str(e)
    if errors:
        raise SettingsError(f"{ns.namespace}: {len(errors)} field(s) refused", errors)
    return planned


def _empty_secret(value: Any) -> bool:
    raw = value.get_secret_value() if isinstance(value, SecretStr) else value
    return isinstance(raw, str) and not raw


def check_entry_limits(
    ns: NamespaceSpec, layers: Layers[Any], scope: Scope, planned: dict[str, tuple[FieldSpec, Any]]
) -> None:
    """Refuse a change after which a view (`layers`: the app's alone, or an
    identity's over the app's) would see more entries than a collection
    allows. Only a change that adds entries is refused: a view already over
    the limit (an app entry added after a user's) can still be edited."""
    written = set(layers.layer(scope))
    for key, (_, value) in planned.items():
        (written.discard if value is None else written.add)(key)
    before = layers.keys_by_scope()
    after: dict[Scope, Iterable[str]] = {**before, scope: written}
    for name, coll in ns.collections.items():
        limit = coll.collection.max_entries
        seen, will_see = entry_ids(coll, before), entry_ids(coll, after)
        if len(will_see) > limit and not will_see <= seen:
            raise SettingsError(f"{ns.namespace}.{name}: at most {limit} entries", {name: f"at most {limit} entries"})


# ── schema ───────────────────────────────────────────────────────────


def _inline(node: Any, defs: dict[str, Any], seen: frozenset[str] = frozenset()) -> Any:
    """`node` with every `$ref` into `defs` replaced by its definition, at any
    depth (`items`, `anyOf`, nested models), since the returned field schemas
    carry no `$defs`. A recursive model keeps its reference at the repeat."""
    if isinstance(node, list):
        return [_inline(item, defs, seen) for item in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        name = ref.removeprefix("#/$defs/")
        if name in seen or name not in defs:
            return {k: v for k, v in node.items() if k != "$ref"} | {"type": "object"}
        rest = {k: v for k, v in node.items() if k != "$ref"}
        return {**_inline(defs[name], defs, seen | {name}), **_inline(rest, defs, seen)}
    return {k: _inline(v, defs, seen) for k, v in node.items()}


def _field_schema(spec: FieldSpec, scope: Scope, defs: dict[str, Any], props: dict[str, Any]) -> dict[str, Any]:
    out = dict(_inline(props[spec.name], defs))
    if spec.secret:
        out = {k: v for k, v in out.items() if k != "default"} | {"writeOnly": True, "format": "password"}
    out["x-pincer-key"] = spec.key
    out["x-pincer-scopes"] = sorted(spec.scopes)
    if scope == APP and spec.env_names:
        out["x-pincer-env"] = list(spec.env_names)
    if spec.fallback:
        out["x-pincer-fallback"] = spec.fallback
    return out


def _model_schema(owner: type[RuntimeEntry], specs: dict[str, FieldSpec], scope: Scope) -> dict[str, Any]:
    # By field name: the API and the stored keys use field names, not env aliases.
    full = owner.model_json_schema(by_alias=False)
    defs, props = full.get("$defs", {}), full.get("properties", {})
    out: dict[str, Any] = {"type": "object", "title": full.get("title", owner.__name__), "properties": {}}
    if description := full.get("description"):
        out["description"] = description
    for name, spec in specs.items():
        if scope in spec.scopes:
            out["properties"][name] = _field_schema(spec, scope, defs, props)
    return out


def schema(scope: Scope) -> dict[str, Any]:
    """The JSON Schema of every namespace, nested by namespace segment
    (`tools` → `email`), with only the fields `scope` may set."""
    tree: dict[str, Any] = {"type": "object", "properties": {}}
    for ns in get_registry().by_namespace.values():
        node = _model_schema(ns.model, ns.fields, scope)
        for name, coll in ns.collections.items():
            entry = _model_schema(coll.entry, coll.fields, scope)
            if entry["properties"]:
                node["properties"][name] = {
                    "type": "object",
                    "propertyNames": {"enum": sorted(coll.collection.ids)},
                    "maxProperties": coll.collection.max_entries,
                    "additionalProperties": entry,
                    "x-pincer-default-entry": coll.collection.default,
                }
        if not node["properties"]:
            continue
        node["x-pincer-namespace"] = ns.namespace
        node["x-pincer-module"] = ns.module
        cursor = tree
        *parents, leaf = ns.namespace.split(".")
        for segment in parents:
            cursor = cursor["properties"].setdefault(segment, {"type": "object", "properties": {}})
        cursor["properties"][leaf] = node
    return tree
