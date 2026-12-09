"""Endpoint capabilities come from the provider lists in the settings (issue #358)."""

from __future__ import annotations

import pytest

from pincer.config import Settings
from pincer.llm.capabilities import endpoint_capabilities


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


def test_by_default_anthropic_and_the_configured_compatible_name_take_the_betas():
    settings = _settings(anthropic_compatible_provider="foundry")

    assert settings.server_compaction_providers is None  # precondition: nothing configured
    assert endpoint_capabilities(settings, "anthropic").drop_block
    assert endpoint_capabilities(settings, "foundry").drop_block
    assert endpoint_capabilities(settings, "foundry").server_compaction
    assert not endpoint_capabilities(settings, "openai").drop_block
    assert not endpoint_capabilities(settings, "other").server_compaction


@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        ("foundry", {"foundry": True, "anthropic": False}),
        ("anthropic, foundry", {"foundry": True, "anthropic": True}),
        ("none", {"foundry": False, "anthropic": False}),
        ([], {"foundry": False, "anthropic": False}),
    ],
    ids=["explicit list", "list with spaces", "none is off", "empty list is off"],
)
def test_an_explicit_list_replaces_the_default(listed, expected):
    settings = _settings(anthropic_compatible_provider="foundry", server_compaction_providers=listed)

    assert settings.server_compaction_providers is not None  # precondition: the list was read
    assert {name: endpoint_capabilities(settings, name).drop_block for name in expected} == expected
    assert {name: endpoint_capabilities(settings, name).server_compaction for name in expected} == expected


def test_tool_changes_are_anthropic_itself_by_default_and_follow_the_list_of_endpoints_taking_betas():
    settings = _settings(anthropic_compatible_provider="foundry")

    assert settings.tool_changes_providers == ["anthropic"]  # precondition: nothing configured
    assert endpoint_capabilities(settings, "anthropic").tool_changes
    assert endpoint_capabilities(settings, "foundry").drop_block  # precondition: it does take the other betas
    assert not endpoint_capabilities(settings, "foundry").tool_changes  # but it is not listed for this one
    assert not endpoint_capabilities(settings, "openai").tool_changes
    unlisted = _settings(server_compaction_providers="none")
    assert not endpoint_capabilities(unlisted, "anthropic").tool_changes  # an operator who lists no betas gets none


@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        ("anthropic, foundry", {"anthropic": True, "foundry": True}),
        ("foundry", {"anthropic": False, "foundry": True}),
        ("none", {"anthropic": False, "foundry": False}),
        ([], {"anthropic": False, "foundry": False}),
    ],
    ids=["both", "only the compatible one", "none is off", "empty list is off"],
)
def test_an_endpoint_is_deferred_when_it_is_listed_and_takes_betas(listed, expected):
    settings = _settings(anthropic_compatible_provider="foundry", tool_changes_providers=listed)

    assert {name: endpoint_capabilities(settings, name).tool_changes for name in expected} == expected


def test_a_listed_endpoint_that_takes_no_betas_is_not_deferred():
    settings = _settings(
        anthropic_compatible_provider="foundry",
        tool_changes_providers="anthropic, foundry",
        server_compaction_providers="anthropic",
    )

    assert settings.tool_changes_providers == ["anthropic", "foundry"]  # precondition: it is listed
    assert not endpoint_capabilities(settings, "foundry").tool_changes


@pytest.mark.parametrize("field", ["responses_api_providers", "server_compaction_providers", "tool_changes_providers"])
@pytest.mark.parametrize(
    ("given", "parsed"),
    [
        ("openai, vllm", ["openai", "vllm"]),
        ("none", []),
        ("None", []),
        (" NONE ", []),
        ("none, openai", ["none", "openai"]),
        (["openai"], ["openai"]),
        ([], []),
    ],
    ids=["csv with spaces", "none", "None", "padded NONE", "none beside a name", "list", "empty list"],
)
def test_both_provider_lists_are_read_the_same_way(field, given, parsed):
    assert getattr(_settings(**{field: given}), field) == parsed


def test_none_in_the_environment_turns_the_list_off(monkeypatch):
    monkeypatch.setenv("PINCER_SERVER_COMPACTION_PROVIDERS", "None")

    settings = _settings(anthropic_compatible_provider="foundry")

    assert settings.server_compaction_providers == []
    assert not endpoint_capabilities(settings, "anthropic").drop_block


def test_an_unnamed_compatible_endpoint_does_not_make_an_empty_name_capable():
    settings = _settings()

    assert settings.anthropic_compatible_provider == ""  # precondition: no compatible endpoint configured
    assert not endpoint_capabilities(settings, "").drop_block
