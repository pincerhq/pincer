"""Resolution, change and schema of runtime settings: what `get`, `explain`,
`update` and `schema` do. Internal; the package exposes the four functions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import structlog
from pydantic import SecretStr

from pincer.config.runtime import _crypto, _store
from pincer.config.runtime._model import (
    APP,
    USER,
    RuntimeEntry,
    RuntimeSettings,
    Scope,
    SettingsError,
    UnknownNamespaceError,
)
from pincer.config.runtime._registry import CollectionSpec, FieldSpec, NamespaceSpec, Registry, get_registry

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from pincer.models.settings import RuntimeSetting

logger = structlog.get_logger(__name__)

Source = Literal["default", "env", "app", "user"]
_ABSENT = object()


def _namespace(registry: Registry, model: type[RuntimeSettings]) -> NamespaceSpec:
    spec = registry.namespace(model)
    if spec is None:
        raise UnknownNamespaceError(f"{model.__qualname__} is not a registered settings namespace")
    return spec


def namespace_named(name: str) -> type[RuntimeSettings]:
    """The model registered under `name`; `UnknownNamespaceError` otherwise."""
    spec = get_registry().by_namespace.get(name)
    if spec is None:
        raise UnknownNamespaceError(name)
    return spec.model


@dataclass
class _Layers:
    """One namespace's stored rows, by scope and key."""

    app: dict[str, RuntimeSetting]
    user: dict[str, RuntimeSetting]

    @classmethod
    def of(cls, settings: list[RuntimeSetting]) -> _Layers:
        return cls(
            app={row.key: row for row in settings if row.profile_id is None},
            user={row.key: row for row in settings if row.profile_id is not None},
        )

    def entry_ids(self, coll: CollectionSpec) -> set[str]:
        """The allowed entry ids that have a row in a layer an entry field allows."""
        found: set[str] = set()
        for layer, scope in ((self.user, USER), (self.app, APP)):
            for key in layer:
                if not key.startswith(coll.prefix):
                    continue
                parts = key[len(coll.prefix) :].split(".")
                spec = coll.fields.get(parts[-1]) if len(parts) == 2 else None
                if spec is not None and scope in spec.scopes and parts[0] in coll.collection.ids:
                    found.add(parts[0])
        return found


def _decode(spec: FieldSpec, row: RuntimeSetting) -> Any:
    """A stored row's value, or `_ABSENT` when it cannot be used (a secret
    that does not open, a value the field no longer accepts)."""
    if spec.secret:
        if row.secret is None:
            return _ABSENT
        plain = _crypto.open_sealed(row.secret, row.key_version, key=row.key, profile_id=row.profile_id)
        if plain is None:
            logger.warning("settings_secret_unreadable", key=row.key)
            return _ABSENT
        return SecretStr(plain)
    try:
        return spec.validate(row.value)
    except ValueError:
        logger.warning("settings_stored_value_invalid", key=row.key)
        return _ABSENT


def _resolve(ns: NamespaceSpec, spec: FieldSpec, key: str, layers: _Layers) -> tuple[Any, Source]:
    """user row → app row → (an entry field: its namespace-level field) → env → default."""
    for layer, scope in ((layers.user, USER), (layers.app, APP)):
        if scope in spec.scopes and key in layer and (value := _decode(spec, layer[key])) is not _ABSENT:
            return value, scope
    if spec.fallback is not None:
        name = spec.fallback.rsplit(".", 1)[1]
        return _resolve(ns, ns.fields[name], spec.fallback, layers)
    if spec.env_set:
        return spec.env_value, "env"
    return spec.default, "default"


def _entry_values(ns: NamespaceSpec, coll: CollectionSpec, entry_id: str, layers: _Layers) -> dict[str, Any]:
    return {name: _resolve(ns, spec, coll.entry_key(entry_id, name), layers) for name, spec in coll.fields.items()}


def _build(ns: NamespaceSpec, layers: _Layers) -> RuntimeSettings:
    values: dict[str, Any] = {name: _resolve(ns, spec, spec.key, layers)[0] for name, spec in ns.fields.items()}
    for name, coll in ns.collections.items():
        values[name] = {
            entry_id: coll.entry.model_validate(
                {k: v for k, (v, _) in _entry_values(ns, coll, entry_id, layers).items()}
            )
            for entry_id in sorted(layers.entry_ids(coll))
        }
    return ns.model.model_validate(values)


def _shown(spec: FieldSpec, value: Any) -> Any:
    """A value as the API shows it: a secret only says whether it is set."""
    if spec.secret:
        return {"set": bool(value is not None and isinstance(value, SecretStr) and value.get_secret_value())}
    return spec.to_json(value)


async def _layers(ns: NamespaceSpec, user: str | None, url: str | None, session: AsyncSession | None) -> _Layers:
    async with _store.unit_of_work(url, session) as s:
        return _Layers.of(await _store.rows(s, ns.namespace, user))


# ── get / explain ────────────────────────────────────────────────────


async def get[M: RuntimeSettings](
    model: type[M], user: str | None = None, *, url: str | None = None, session: AsyncSession | None = None
) -> M:
    """The namespace's settings, resolved for `user` (an identity name), or
    app-wide when `user` is None. A name with no profile has no user rows."""
    ns = _namespace(get_registry(), model)
    return _build(ns, await _layers(ns, user, url, session))  # type: ignore[return-value]


async def get_entry[E: RuntimeEntry](
    entry: type[E],
    user: str | None = None,
    entry_id: str | None = None,
    *,
    url: str | None = None,
    session: AsyncSession | None = None,
) -> E:
    """One collection entry for `user`, with its fallbacks filled in, even when
    it has no row yet (its `missing()` then says what to set). `entry_id`
    defaults to the collection's `default`."""
    found = get_registry().collection_for(entry)
    if found is None:
        raise UnknownNamespaceError(f"{entry.__qualname__} is not the entry model of one registered collection")
    ns, coll = found
    chosen = entry_id or coll.collection.default
    if chosen not in coll.collection.ids:
        raise SettingsError(f"{coll.prefix}{chosen}: not an allowed entry id")
    values = _entry_values(ns, coll, chosen, await _layers(ns, user, url, session))
    return entry.model_validate({name: value for name, (value, _) in values.items()})


async def explain(
    model: type[RuntimeSettings],
    user: str | None = None,
    *,
    url: str | None = None,
    session: AsyncSession | None = None,
) -> dict[str, Any]:
    """Each field's value and where it came from (`default`, `env`, `app`,
    `user`): `{"smtp_host": {"value": ..., "source": "env"}, "accounts":
    {"primary": {"username": {...}}}}`. A secret's value is `{"set": bool}`.

    Collections list every entry that has a row, and their default entry."""
    ns = _namespace(get_registry(), model)
    layers = await _layers(ns, user, url, session)
    out: dict[str, Any] = {}
    for name, spec in ns.fields.items():
        value, source = _resolve(ns, spec, spec.key, layers)
        out[name] = {"value": _shown(spec, value), "source": source}
    for name, coll in ns.collections.items():
        ids = layers.entry_ids(coll) | {coll.collection.default}
        out[name] = {
            entry_id: {
                field: {"value": _shown(coll.fields[field], value), "source": source}
                for field, (value, source) in _entry_values(ns, coll, entry_id, layers).items()
            }
            for entry_id in sorted(ids)
        }
    return out


async def missing(
    model: type[RuntimeSettings],
    user: str | None = None,
    *,
    url: str | None = None,
    session: AsyncSession | None = None,
) -> list[str]:
    """What is still needed before the namespace can be used: its own
    `missing()`, then each collection entry's, as `<collection>.<id>.<field>`
    (the default entry always counts, set up or not)."""
    ns = _namespace(get_registry(), model)
    layers = await _layers(ns, user, url, session)
    needed = list(_build(ns, layers).missing())
    for name, coll in ns.collections.items():
        for entry_id in sorted(layers.entry_ids(coll) | {coll.collection.default}):
            values = _entry_values(ns, coll, entry_id, layers)
            entry = coll.entry.model_validate({k: v for k, (v, _) in values.items()})
            needed += [f"{name}.{entry_id}.{field}" for field in entry.missing()]
    return needed


# ── update ───────────────────────────────────────────────────────────


def flatten(model: type[RuntimeSettings], nested: dict[str, Any]) -> dict[str, Any]:
    """A nested change, as the API sends it, as the keys `update` takes:
    `{"accounts": {"primary": {"username": "x"}}}` → `{"accounts.primary.username": "x"}`.
    An entry set to `None` resets each of its fields."""
    ns = _namespace(get_registry(), model)
    flat: dict[str, Any] = {}
    for name, value in nested.items():
        coll = ns.collections.get(name)
        if coll is None or not isinstance(value, dict):
            flat[name] = value
            continue
        for entry_id, fields in value.items():
            if fields is None:
                flat.update({f"{name}.{entry_id}.{field}": None for field in coll.fields})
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


async def update(
    model: type[RuntimeSettings],
    scope: Scope,
    changes: dict[str, Any],
    *,
    user: str | None = None,
    actor: str | None = None,
    url: str | None = None,
    session: AsyncSession | None = None,
) -> list[str]:
    """Save changes to one scope of a namespace: the app's, or `user`'s.

    `changes` maps a field (`smtp_host`) or an entry field
    (`accounts.primary.username`) to its new value; `None` resets it, deleting
    its row. Every key is checked against its scopes and every value
    validated before anything is written; a refusal raises `SettingsError`
    and writes nothing. Completeness is not checked: a partial setup saves.

    Only changed rows are written, in one transaction with a `CONFIG_CHANGE`
    audit row in which secret values are redacted. Returns the changed keys.
    """
    ns = _namespace(get_registry(), model)
    if scope not in (APP, USER):
        raise SettingsError(f"unknown scope {scope!r}")
    if (scope == USER) != (user is not None):
        raise SettingsError("user settings need a user, app settings must not have one")

    errors: dict[str, str] = {}
    planned: dict[str, tuple[FieldSpec, Any]] = {}
    for rel, value in changes.items():
        spec, why = _field_for(ns, rel)
        if spec is None:
            errors[rel] = why
        elif scope not in spec.scopes:
            errors[rel] = f"cannot be set in the {scope} scope"
        elif value is None:
            planned[rel] = (spec, None)
        else:
            try:
                planned[rel] = (spec, spec.validate(value))
            except ValueError as e:
                errors[rel] = str(e)
    if errors:
        raise SettingsError(f"{ns.namespace}: {len(errors)} field(s) refused", errors)

    async with _store.unit_of_work(url, session) as s:
        pid = None
        if user is not None:
            pid = await _store.profile_id(s, user)
            if pid is None:
                raise SettingsError(f"unknown identity {user!r}")
        existing = await _store.scope_rows(s, ns.namespace, pid)
        _check_entry_limits(ns, existing, planned)

        changed: list[str] = []
        audited: dict[str, Any] = {}
        for rel, (spec, value) in planned.items():
            key = f"{ns.namespace}.{rel}"
            row = existing.get(key)
            if value is None:
                if row is not None:
                    await _store.remove(s, row)
                    changed.append(rel)
                    audited[rel] = None
                continue
            if spec.secret:
                secret = _crypto.seal(value.get_secret_value(), key=key, profile_id=pid)
                _store.put(s, row, pid=pid, key=key, value=None, secret=secret, actor=actor)
                changed.append(rel)
                audited[rel] = "<redacted>"
                continue
            stored = spec.to_json(value)
            if row is not None and row.secret is None and row.value == stored:
                continue
            _store.put(s, row, pid=pid, key=key, value=stored, secret=None, actor=actor)
            changed.append(rel)
            audited[rel] = stored
        if changed:
            await _audit(s, ns, scope, user, actor, audited)
    return changed


def _check_entry_limits(
    ns: NamespaceSpec, existing: dict[str, RuntimeSetting], planned: dict[str, tuple[FieldSpec, Any]]
) -> None:
    for name, coll in ns.collections.items():
        keys = {key for key in existing if key.startswith(coll.prefix)}
        for rel, (_, value) in planned.items():
            key = f"{ns.namespace}.{rel}"
            if key.startswith(coll.prefix):
                (keys.discard if value is None else keys.add)(key)
        ids = {key[len(coll.prefix) :].split(".")[0] for key in keys}
        if len(ids) > coll.collection.max_entries:
            raise SettingsError(
                f"{ns.namespace}.{name}: at most {coll.collection.max_entries} entr(ies)",
                {name: f"at most {coll.collection.max_entries} entries"},
            )


async def _audit(
    session: AsyncSession, ns: NamespaceSpec, scope: Scope, user: str | None, actor: str | None, changes: dict[str, Any]
) -> None:
    from pincer.repositories.audit import AuditLogRepository
    from pincer.security.audit import AuditAction, AuditEntry
    from pincer.services.audit import to_row

    entry = AuditEntry(
        user_id=actor or "system",
        action=AuditAction.CONFIG_CHANGE,
        tool="settings",
        input_summary=f"{scope} {ns.namespace}: {', '.join(sorted(changes))}",
        approved=True,
        metadata={"scope": scope, "namespace": ns.namespace, "profile": user, "changes": changes},
    )
    await AuditLogRepository(session).add_many([to_row(entry)])


# ── schema ───────────────────────────────────────────────────────────


def _inline(prop: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    ref = prop.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return {**defs.get(ref.removeprefix("#/$defs/"), {}), **{k: v for k, v in prop.items() if k != "$ref"}}
    return prop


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
    full = owner.model_json_schema()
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
