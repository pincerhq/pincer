"""What an endpoint takes beyond the basic request (issue #358)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import anthropic
import openai

from pincer.llm.model_params import ReasoningWire

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from pincer.config import Settings

logger = logging.getLogger(__name__)

# Anthropic beta names an endpoint can reject: the one home of these strings, for the requests that send
# them and for the fallback that recognises them in a rejection (the two must stay the same names)
COMPACTION_BETA = "compact-2026-09-04"
BINDING_BETA = "thinking-binding-controls-2026-08-01"
TOOL_CHANGES_BETA = "inline-tools-2026-09-15"
# The message shapes that prove an Anthropic-wire endpoint lacks a beta (deliberately not the bare
# words: the prefix-check 400 names `block_binding` and `compaction_*` codes name `compaction`)
_UNKNOWN_BETA = re.compile(r"Unexpected value\(s\) (.+?) for the `anthropic-beta` header")
# What the API answers to a `tool_addition` block sent without the header (measured live, Anthropic direct): the
# header was lost on the way, as a gateway that strips it does. The beta it names decides the feature. A stored
# compaction block's `tool_changes` sent without the header is answered the same way (measured live, Azure Foundry)
_BETA_REQUIRED = re.compile(
    r"(?:`tool_addition` blocks|a `compaction` block's `tool_changes`) requires? anthropic-beta: ([\w-]+)"
)
# What an endpoint WITHOUT the beta answers to our blocks, as the API's schema validation words it (unmeasured
# live: no such endpoint was available): a system-role message in `messages`, and `tool_addition` as an unknown
# content block type. The role text is anchored on the `messages.N.role` path: it names the request's own field
_ROLE_REJECTED = re.compile(r"(?:^|[\s`'\"])messages\.\d+\.role: Input should be 'user' or 'assistant'")
_TAG_REJECTED = re.compile(r"Input tag 'tool_addition' found using 'type'")
_EXTRA_FIELD = re.compile(
    r"(?:^|[\s.`'\"])(block_binding|compaction|defer_loading|tool_addition|tool_changes)"
    r": Extra inputs are not permitted"
)
# A 404 with one of these body codes says the model or deployment is missing, not the endpoint
_MISSING_MODEL_CODES = frozenset({"model_not_found", "DeploymentNotFound"})
_MISSING_ENDPOINT_STATUSES = frozenset({404, 405, 501})
# How much of what an endpoint said the switch-off WARNING quotes
_SAID_CHARS = 200


class Feature(StrEnum):
    """What an endpoint can prove it lacks (issue #358, D6)."""

    RESPONSES_API = "responses-api"  # /responses -> Chat Completions
    RESPONSES_COMPACT = "responses-compact"  # /responses/compact -> the summary model
    SERVER_COMPACTION = "server-compaction"  # Anthropic's compaction beta -> the summary model
    DROP_BLOCK = "drop-block"  # Anthropic's thinking-binding beta -> none
    TOOL_CHANGES = "tool-changes"  # Anthropic's inline-tools beta (deferred tools) -> the conversation's tool list


# How many times one call is sent while rejections teach it something: the first try and one more per feature
# (a switch is never undone, so no endpoint can make a call fail that often for a reason it is walked past)
MAX_TRIES = len(Feature) + 1
# The feature each request field stands for, when an endpoint answers "<field>: Extra inputs are not permitted"
# (the wording for `defer_loading` and `tool_addition` is the same documented family, not yet measured live)
_FIELD_FEATURES = {
    "block_binding": Feature.DROP_BLOCK,
    "compaction": Feature.SERVER_COMPACTION,
    "defer_loading": Feature.TOOL_CHANGES,
    "tool_addition": Feature.TOOL_CHANGES,
    "tool_changes": Feature.TOOL_CHANGES,  # a stored compaction block's field
}
# The feature each beta name stands for
_BETA_FEATURES = {
    COMPACTION_BETA: Feature.SERVER_COMPACTION,
    BINDING_BETA: Feature.DROP_BLOCK,
    TOOL_CHANGES_BETA: Feature.TOOL_CHANGES,
}
# What the role shape's match starts with besides the path it names
_PATH_LEAD = " \t\r\n`'\""
# What an Anthropic-wire 400 can say that proves a missing feature: each message shape, with how its match names
# the features and what the endpoint said (the text the match covers, `message` being the whole answer). A shape
# earlier in the table wins a feature over a later one
_ANTHROPIC_SHAPES: tuple[tuple[re.Pattern[str], Callable[[re.Match[str], str], dict[Feature, str]]], ...] = (
    (
        _UNKNOWN_BETA,
        lambda m, _: {
            _BETA_FEATURES[name]: m.group(0) for name in re.findall(r"`([^`]+)`", m.group(1)) if name in _BETA_FEATURES
        },
    ),
    (
        _BETA_REQUIRED,
        lambda m, _: {_BETA_FEATURES[m.group(1)]: m.group(0)} if m.group(1) in _BETA_FEATURES else {},
    ),
    (_EXTRA_FIELD, lambda m, message: {_FIELD_FEATURES[m.group(1)]: message[m.start(1) : m.end()]}),
    (_ROLE_REJECTED, lambda m, _: {Feature.TOOL_CHANGES: m.group(0).lstrip(_PATH_LEAD)}),
    (_TAG_REJECTED, lambda m, _: {Feature.TOOL_CHANGES: m.group(0)}),
)
# What the process logs once when an endpoint loses a feature, and what doctor lists
_SWITCHED_OFF_LOG = {
    Feature.RESPONSES_API: "Endpoint %s answered %d on /responses: it has no Responses API, so it uses Chat "
    "Completions from now on (until restart); reasoning is no longer kept across turns on it",
    Feature.RESPONSES_COMPACT: "Endpoint %s answered %d on /responses/compact: it has no server compaction, so its "
    "conversations are compacted by the summary model from now on (until restart)",
    Feature.SERVER_COMPACTION: "Endpoint %s rejected the compaction beta (HTTP %d): server compaction is off for it, "
    "so its conversations are compacted by the summary model and stored compaction blocks are sent as text, "
    "from now on (until restart)",
    Feature.DROP_BLOCK: "Endpoint %s rejected the thinking-binding beta (HTTP %d): drop_block is off for it from "
    "now on (until restart)",
    Feature.TOOL_CHANGES: "Endpoint %s rejected the mid-conversation tool-changes beta (HTTP %d): deferred tools are "
    "off for it from now on, so each request declares the conversation's tool list (until restart)",
}
_SWITCHED_OFF_LABEL = {
    Feature.RESPONSES_API: "Responses API (HTTP %d) -> Chat Completions",
    Feature.RESPONSES_COMPACT: "/responses/compact (HTTP %d) -> summary model",
    Feature.SERVER_COMPACTION: "server compaction (HTTP %d) -> summary model",
    Feature.DROP_BLOCK: "drop_block (HTTP %d) -> off",
    Feature.TOOL_CHANGES: "tool changes (HTTP %d) -> list mode",
}


@dataclass(frozen=True)
class SwitchedOff:
    endpoint: str
    feature: Feature
    status: int

    @property
    def label(self) -> str:
        return f"{self.endpoint}: {_SWITCHED_OFF_LABEL[self.feature] % self.status}"


class FeatureSwitches:
    """The features endpoints proved they lack, remembered for the life of the process (in memory)."""

    def __init__(self) -> None:
        self._off: dict[tuple[str, Feature], int] = {}

    def is_off(self, endpoint: str, feature: Feature) -> bool:
        return (endpoint, feature) in self._off

    def switch_off(self, endpoint: str, feature: Feature, status: int, said: str = "") -> bool:
        """Remember that `endpoint` lacks `feature`; True the first time, which logs the WARNING once, with
        `said` (what the endpoint answered, cut at `_SAID_CHARS`) when there is one."""
        if (endpoint, feature) in self._off:
            return False
        self._off[(endpoint, feature)] = status
        if said:
            cut = said if len(said) <= _SAID_CHARS else said[:_SAID_CHARS] + "..."
            logger.warning(_SWITCHED_OFF_LOG[feature] + '; the endpoint said: "%s"', endpoint, status, cut)
        else:
            logger.warning(_SWITCHED_OFF_LOG[feature], endpoint, status)
        return True

    def listed(self) -> list[SwitchedOff]:
        return [SwitchedOff(endpoint, feature, status) for (endpoint, feature), status in sorted(self._off.items())]

    def reset(self) -> None:
        self._off.clear()


SWITCHES = FeatureSwitches()


@dataclass(frozen=True)
class EndpointCapabilities:
    """The features one provider's endpoint takes: what the settings list, minus what it proved it lacks."""

    server_compaction: bool
    drop_block: bool
    responses_api: bool = False
    responses_compact: bool = False
    # Mid-conversation tool changes (`TOOL_CHANGES_BETA`): the endpoints that take betas and are in
    # `tool_changes_providers` (`anthropic` by default), until one rejects the beta and falls back to the list
    tool_changes: bool = False


def endpoint_capabilities(settings: Settings, provider: str) -> EndpointCapabilities:
    """What ``provider``'s endpoint takes: the Anthropic betas when it is in
    ``server_compaction_providers`` (default: ``anthropic`` and the configured compatible name); the
    Responses API when it is in ``responses_api_providers`` (default: ``openai``, ``azure``, ``azure-openai``)."""
    listed = settings.server_compaction_providers
    if listed is None:
        listed = ["anthropic", settings.anthropic_compatible_provider]
    takes_betas = bool(provider) and provider in listed
    responses_api = (
        bool(provider)
        and provider in settings.responses_api_providers
        and not SWITCHES.is_off(provider, Feature.RESPONSES_API)
    )
    return EndpointCapabilities(
        server_compaction=takes_betas and not SWITCHES.is_off(provider, Feature.SERVER_COMPACTION),
        drop_block=takes_betas and not SWITCHES.is_off(provider, Feature.DROP_BLOCK),
        responses_api=responses_api,
        responses_compact=responses_api and not SWITCHES.is_off(provider, Feature.RESPONSES_COMPACT),
        tool_changes=takes_betas
        and provider in settings.tool_changes_providers
        and not SWITCHES.is_off(provider, Feature.TOOL_CHANGES),
    )


def unsupported_features(error: BaseException) -> frozenset[Feature]:
    """The features an API error proves the endpoint lacks; empty for every other error (a 429, a 5xx, any
    other 400 or 404). Only these shapes count:

    - OpenAI wire: 404, 405 or 501 on `/responses`; 404 on `/responses/compact`; in neither case a 404 whose
      body code names a missing model or deployment (`model_not_found`, `DeploymentNotFound`);
    - Anthropic wire, a 400 whose message is Anthropic's unknown-beta text naming a beta, or its "`tool_addition`
      blocks require anthropic-beta: <beta>" or "a `compaction` block's `tool_changes` requires anthropic-beta: <beta>"
      (the header was stripped or never sent; only a beta Pincer sends counts), or
      `<field>: Extra inputs are not permitted` for `block_binding`, `compaction`, `defer_loading`,
      `tool_addition` or `tool_changes`, or the schema's 400 to a `tool_addition` message without the beta
      (`messages.N.role: Input should be 'user' or 'assistant'`, `Input tag 'tool_addition' found using
      'type'`; unmeasured live). Our own 400s about deferred tools (an addition naming an undeclared tool, a
      breakpoint on a deferred tool) are bugs in a request, not a missing feature, and prove nothing.
    """
    return frozenset(_matches(error))


def _matches(error: BaseException) -> dict[Feature, str]:
    """The features `unsupported_features` finds in `error`, each with what the endpoint said: the text the
    shape matched on an Anthropic-wire error (never the rest of its message, which a gateway may fill with the
    request), and "" on an OpenAI-wire one (its path and status are the evidence)."""
    if isinstance(error, openai.APIStatusError):
        if _error_code(error) in _MISSING_MODEL_CODES:
            return {}  # the model or deployment is missing, not the endpoint's feature
        path = error.response.request.url.path.rstrip("/")
        if path.endswith("/responses/compact"):
            return {Feature.RESPONSES_COMPACT: ""} if error.status_code == 404 else {}
        if path.endswith("/responses") and error.status_code in _MISSING_ENDPOINT_STATUSES:
            return {Feature.RESPONSES_API: ""}
        return {}
    if isinstance(error, anthropic.APIStatusError) and error.status_code == 400:
        message = anthropic_error_field(error, "message")
        found: dict[Feature, str] = {}
        for pattern, resolve in _ANTHROPIC_SHAPES:
            if (match := pattern.search(message)) is not None:
                for feature, said in resolve(match, message).items():
                    found.setdefault(feature, said)
        return found
    return {}


def _error_code(error: openai.APIStatusError) -> str | None:
    body: Any = error.body
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def anthropic_error_field(error: anthropic.APIStatusError, field: str) -> str:
    """``field`` (``"type"``, ``"message"``) of the error an Anthropic body carries
    (``{"type": "error", "error": {...}}``), or "" when the body has no such string."""
    body: Any = error.body
    inner = body.get("error") if isinstance(body, dict) else None
    value = inner.get(field) if isinstance(inner, dict) else None
    return value if isinstance(value, str) else ""


def reasoning_wire(settings: Settings, provider: str) -> ReasoningWire | None:
    """The request format ``provider``'s endpoint speaks, which is what reasoning settings are resolved for:
    the Responses API or Chat Completions for an OpenAI-wire endpoint (see ``EndpointCapabilities``), the
    Messages API for an Anthropic-wire one, None for a name that is not configured. The one place that
    decides it: the providers, the startup check, ``pincer doctor`` and the smoke script all ask here."""
    from pincer.llm.router import is_openai_wire  # the router imports the providers, which import this module

    if is_openai_wire(settings, provider):
        return (
            ReasoningWire.OPENAI_RESPONSES
            if endpoint_capabilities(settings, provider).responses_api
            else ReasoningWire.OPENAI
        )
    if provider == "anthropic" or (provider and provider == settings.anthropic_compatible_provider):
        return ReasoningWire.ANTHROPIC
    return None


def learn_from_error(
    settings: Settings,
    provider: str,
    error: BaseException,
    before: EndpointCapabilities,
    sent_betas: Iterable[str] = (),
) -> bool:
    """Switch off the features `error` proves `provider`'s endpoint lacks (the WARNING is logged on the first
    switch only), and say whether the request is worth sending again: True when the endpoint's capabilities now
    differ from `before`, those the failed request was built with, or when a feature the error names is now off
    and the failed request carried its beta (`sent_betas`). The second case covers a stored compaction block's
    `tool_changes`, which carry the inline-tools beta on any endpoint that takes betas, not only those listed in
    `tool_changes_providers`: the request rebuilt without the beta reads the block as text. Both hold when another
    request switched the feature off first (two can fail at once). A feature the request did not use is never
    retried for, since the rebuilt request would be the same one. A switch is never undone, so
    a caller that retries while this says True makes at most one retry per feature of the endpoint (three
    on the Anthropic wire): an endpoint that rejects its betas one field at a time (a gateway that strips
    the `anthropic-beta` header) is walked down to the plain request, and the caller's message is answered."""
    status = error.status_code if isinstance(error, openai.APIStatusError | anthropic.APIStatusError) else 0
    found = _matches(error)
    for feature, said in found.items():
        SWITCHES.switch_off(provider, feature, status, said)
    if endpoint_capabilities(settings, provider) != before:
        return True
    carried = {_BETA_FEATURES[name] for name in sent_betas if name in _BETA_FEATURES}
    return any(feature in carried and SWITCHES.is_off(provider, feature) for feature in found)
