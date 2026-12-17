"""The building blocks a settings schema is written with: `RuntimeSettings`,
`RuntimeEntry`, the scope markers and `Collection`. Internal; the package
re-exports them."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, SecretStr

Scope = Literal["app", "user"]
APP: Final[Scope] = "app"
USER: Final[Scope] = "user"
SCOPES: Final[frozenset[Scope]] = frozenset({APP, USER})

#: One segment of a namespace or a collection entry id.
SEGMENT = re.compile(r"[a-z][a-z0-9_]*")


class SettingsError(ValueError):
    """A change that cannot be saved: an unknown field, a field outside the
    caller's scope, an entry id the collection does not allow, an invalid
    value. `errors` maps each refused key to why; the API answers 422."""

    def __init__(self, message: str, errors: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or {}


class UnknownNamespaceError(LookupError):
    """No registered namespace has this name; the API answers 404."""


class SettingsSchemaError(RuntimeError):
    """The settings schema in code is broken. Raised when the registry is
    built, which stops startup."""


@dataclass(frozen=True)
class ScopeMarker:
    """`Annotated` metadata that overrides the model's default scopes for one field."""

    scopes: frozenset[Scope]


AppOnly: Final = ScopeMarker(frozenset({APP}))
UserOnly: Final = ScopeMarker(frozenset({USER}))


class Collection:
    """`Annotated` metadata of a `dict[str, SomeEntry]` field: keyed entries,
    stored as `<namespace>.<field>.<id>.<entry field>`.

    `ids` lists the entry ids allowed, `max_entries` how many may exist at
    once, and `default` the entry a tool gets when it asks for the entry
    model (optional when only one id is allowed).
    """

    __slots__ = ("default", "ids", "max_entries")

    def __init__(self, *, ids: set[str] | frozenset[str], max_entries: int, default: str | None = None) -> None:
        self.ids = frozenset(ids)
        self.max_entries = max_entries
        if default is None and len(self.ids) == 1:
            default = next(iter(self.ids))
        if default is None or default not in self.ids:
            raise SettingsSchemaError("Collection: `default` must be one of `ids`")
        self.default: str = default

    def __repr__(self) -> str:
        return f"Collection(ids={sorted(self.ids)}, max_entries={self.max_entries}, default={self.default!r})"


def _check_namespace(cls_name: str, namespace: str) -> None:
    segments = namespace.split(".")
    if len(segments) < 2 or not all(SEGMENT.fullmatch(segment) for segment in segments):
        raise SettingsSchemaError(
            f"{cls_name}: namespace {namespace!r} must be lowercase dot-separated segments "
            "of [a-z][a-z0-9_]*, at least two of them (e.g. 'tools.email')"
        )


def _check_scopes(cls_name: str, scopes: Any) -> frozenset[Scope]:
    chosen = frozenset(scopes)
    if not chosen <= SCOPES:
        raise SettingsSchemaError(f"{cls_name}: unknown scopes {sorted(chosen - SCOPES)}; use APP and USER")
    return chosen  # type: ignore[return-value]


if TYPE_CHECKING:
    from pydantic._internal._model_construction import ModelMetaclass as _ModelMeta
else:
    # pydantic's metaclass takes the class body as a parameter named `namespace`,
    # so a `namespace=` class keyword would collide with it. This one takes the
    # body positionally and keeps `namespace` and `scopes` for itself.
    _ModelMeta = type(BaseModel)


class _SettingsMeta(_ModelMeta):
    def __new__(
        mcs,  # noqa: N804
        cls_name: str,
        bases: tuple[type, ...],
        attrs: dict[str, Any],
        /,
        namespace: str | None = None,
        scopes: Any = None,
        **kwargs: Any,
    ) -> Any:
        # pydantic takes the names a class body can see from the frame two
        # levels up, which is this `__new__` rather than the defining scope.
        # Hand it the defining scope (None at module level, as pydantic does)
        # and finish a model whose annotations needed it.
        frame = sys._getframe(1)
        local_names = None if frame.f_locals is frame.f_globals else dict(frame.f_locals)
        kwargs.setdefault("__pydantic_reset_parent_namespace__", False)
        cls: Any = super().__new__(mcs, cls_name, bases, attrs, **kwargs)
        cls.__pydantic_parent_namespace__ = local_names
        if not cls.__pydantic_complete__:
            cls.model_rebuild(raise_errors=False, _types_namespace={})
        if scopes is not None:
            cls.settings_scopes = _check_scopes(cls_name, scopes)
        if namespace is not None:
            if not hasattr(cls, "settings_namespace"):
                raise SettingsSchemaError(f"{cls_name}: only a RuntimeSettings model has a namespace")
            _check_namespace(cls_name, namespace)
            cls.settings_namespace = namespace
        return cls


class RuntimeEntry(BaseModel, metaclass=_SettingsMeta):
    """A group of runtime settings fields: an entry of a `Collection`, and the
    base of `RuntimeSettings`.

    `class Account(RuntimeEntry, scopes={USER})`: `scopes` are the default
    scopes of every field; `AppOnly` / `UserOnly` in a field's `Annotated`
    metadata override them. A `SecretStr` field is a secret.
    """

    model_config = ConfigDict(extra="forbid", validate_by_name=True, validate_by_alias=True)

    settings_scopes: ClassVar[frozenset[Scope]] = frozenset()

    def missing(self) -> list[str]:
        """The fields still needed before this group of settings can be used.

        Saving never checks this: a partial setup can always be saved.
        Override it with the completeness rules, including rules that span
        several fields; `unset` covers the plain "these must be filled" rule.
        """
        return []

    def unset(self, *names: str) -> list[str]:
        """Those of `names` with no value: None, a blank string or an empty
        secret, in the order given."""

        def empty(value: Any) -> bool:
            if isinstance(value, SecretStr):
                value = value.get_secret_value()
            return value is None or (isinstance(value, str) and not value.strip())

        return [name for name in names if empty(getattr(self, name))]


class RuntimeSettings(RuntimeEntry):
    """One namespace of runtime settings.

    `class EmailSettings(RuntimeSettings, namespace="tools.email", scopes={APP})`.
    Defining the class does not register it: it is turned on by listing it in
    `pincer.config.runtime.registry.NAMESPACES`.
    """

    settings_namespace: ClassVar[str] = ""
