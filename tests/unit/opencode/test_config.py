from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ansina.config.settings import (
    OpencodePermissionSettings,
    OpencodeSettings,
    Settings,
    TelemetrySettings,
)
from ansina.logging.redaction import redact
from ansina.opencode.config import render_opencode_config
from ansina.opencode.permission_check import find_looser_than_configured


def _settings(tmp_path: Path, **permission_overrides: Any) -> Settings:
    """See `tests/unit/opencode/test_workspace.py`'s own `_settings` docstring
    for why `telemetry`/`opencode` are passed as complete model instances
    rather than through `load_settings()`.
    """
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        permission=OpencodePermissionSettings(**permission_overrides),
    )
    return Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)


def test_render_includes_schema_and_every_permission_key(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    rendered = render_opencode_config(settings)

    assert rendered["$schema"] == "https://opencode.ai/config.json"
    permission = rendered["permission"]
    assert list(permission.keys()) == [
        "*",
        "read",
        "edit",
        "bash",
        "webfetch",
        "websearch",
        "external_directory",
    ]
    assert permission["*"] == "deny"
    assert permission["read"] == "allow"
    assert permission["webfetch"] == "deny"
    assert permission["websearch"] == "deny"
    assert permission["external_directory"] == "deny"


def test_render_edit_workspace_mode_uses_a_relative_double_star_pattern(
    tmp_path: Path,
) -> None:
    """A bare, cwd-relative `"**"` — not an absolute, `workspace_dir`-prefixed
    pattern — confirmed necessary by real-hardware verification (see
    `_render_edit_permission`'s own docstring): `cwd` is always
    `workspace_dir` for every real spawn, so "everything reachable via a
    relative path from here" already *is* "everything inside the workspace,"
    and an absolute pattern never matched a real tool call's own `path` input
    in practice.
    """
    settings = _settings(tmp_path, edit="workspace")

    rendered = render_opencode_config(settings)

    assert rendered["permission"]["edit"] == {"*": "deny", "**": "allow"}


def test_render_edit_deny_and_allow_modes_are_plain_strings(tmp_path: Path) -> None:
    deny_settings = _settings(tmp_path, edit="deny")
    allow_settings = _settings(tmp_path, edit="allow")

    assert render_opencode_config(deny_settings)["permission"]["edit"] == "deny"
    assert render_opencode_config(allow_settings)["permission"]["edit"] == "allow"


def test_render_bash_deny_and_allow_modes_are_plain_strings(tmp_path: Path) -> None:
    deny_settings = _settings(tmp_path, bash="deny")
    allow_settings = _settings(tmp_path, bash="allow")

    assert render_opencode_config(deny_settings)["permission"]["bash"] == "deny"
    assert render_opencode_config(allow_settings)["permission"]["bash"] == "allow"


def test_render_bash_allowlist_emits_deny_floor_then_allow_then_deny_last(
    tmp_path: Path,
) -> None:
    """Emission order is the contract: OpenCode's own documented `bash`/`edit`
    glob-map precedence is last-match-wins, so a denylist glob must be emitted
    *after* the allowlist globs it may overlap with.
    """
    settings = _settings(
        tmp_path,
        bash="allowlist",
        bash_allowlist=("git *", "ls*"),
        bash_denylist=("git push*",),
    )

    bash = render_opencode_config(settings)["permission"]["bash"]

    assert list(bash.items()) == [
        ("*", "deny"),
        ("git *", "allow"),
        ("ls*", "allow"),
        ("git push*", "deny"),
    ]


def test_render_contains_no_ask_value_anywhere(tmp_path: Path) -> None:
    """A headless `--auto` run has nobody to answer a prompt — an `"ask"`
    value would hang a real run until its timeout. Checked against the
    serialized JSON text for the quoted string value `"ask"` specifically
    (not the bare substring "ask", which could otherwise false-positive on
    an unrelated path component, e.g. one containing "task" or "basket") — a
    quoted `"ask"` can only ever appear here as a permission *value*, which
    is exactly what must never happen. This also proves `additional` can't
    sneak one in, since the typed settings model itself can't represent
    `"ask"` at all for the named keys.
    """
    settings = _settings(tmp_path, additional={"glob": "allow", "grep": "deny"})

    rendered_json = json.dumps(render_opencode_config(settings))

    assert '"ask"' not in rendered_json


def test_render_additional_keys_are_appended_after_the_named_keys(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, additional={"glob": "allow", "task": "deny"})

    permission = render_opencode_config(settings)["permission"]

    assert list(permission.keys())[-2:] == ["glob", "task"]
    assert permission["glob"] == "allow"
    assert permission["task"] == "deny"


# --- _render_provider / issue #14's custom-provider block -------------------------


def test_render_omits_provider_block_when_base_url_is_unset(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    rendered = render_opencode_config(settings)

    assert "provider" not in rendered


def test_render_emits_provider_block_with_base_url_only(tmp_path: Path) -> None:
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        provider_base_url="https://litellm.example.com/v1",
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    rendered = render_opencode_config(settings)

    assert rendered["provider"] == {
        "ansina": {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Ansina",
            "options": {"baseURL": "https://litellm.example.com/v1"},
        }
    }


def test_render_emits_provider_api_key_as_env_template_not_a_secret(
    tmp_path: Path,
) -> None:
    """`options.apiKey` must reference the env var *name* via OpenCode's own
    documented `{env:VARNAME}` templating — never the real secret value, which
    this function never even receives (`provider_api_key` isn't read here).
    """
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        provider_base_url="https://litellm.example.com/v1",
        provider_api_key_env="LITELLM_API_KEY",
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    rendered = render_opencode_config(settings)

    assert rendered["provider"]["ansina"]["options"]["apiKey"] == (
        "{env:LITELLM_API_KEY}"
    )
    rendered_json = json.dumps(rendered)
    assert "LITELLM_API_KEY" in rendered_json  # the name
    assert "sk-" not in rendered_json  # never a literal-looking secret


def test_render_omits_api_key_when_provider_api_key_env_is_unset(
    tmp_path: Path,
) -> None:
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        provider_base_url="https://litellm.example.com/v1",
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    rendered = render_opencode_config(settings)

    assert "apiKey" not in rendered["provider"]["ansina"]["options"]


def test_render_provider_block_sits_between_schema_and_permission(
    tmp_path: Path,
) -> None:
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        provider_base_url="https://litellm.example.com/v1",
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    rendered = render_opencode_config(settings)

    assert list(rendered.keys()) == ["$schema", "provider", "permission"]


def test_render_derives_a_models_entry_from_the_ansina_model_setting(
    tmp_path: Path,
) -> None:
    """Found genuinely required by real-hardware verification (see module
    docstring): `opencode run --model ansina/<id>` against a provider with no
    matching `models` entry fails at admission with `provider.no-route`,
    before ever reaching the network.
    """
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        provider_base_url="https://litellm.example.com/v1",
        model="ansina/GLM-5.3-Flash-low",
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    rendered = render_opencode_config(settings)

    assert rendered["provider"]["ansina"]["models"] == {"GLM-5.3-Flash-low": {}}


def test_render_strips_a_variant_suffix_from_the_derived_model_id(
    tmp_path: Path,
) -> None:
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        provider_base_url="https://litellm.example.com/v1",
        model="ansina/some-model#reasoning",
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    rendered = render_opencode_config(settings)

    assert rendered["provider"]["ansina"]["models"] == {"some-model": {}}


def test_render_omits_models_entry_when_model_names_a_different_provider(
    tmp_path: Path,
) -> None:
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        provider_base_url="https://litellm.example.com/v1",
        model="anthropic/claude",
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    rendered = render_opencode_config(settings)

    assert "models" not in rendered["provider"]["ansina"]


def test_render_omits_models_entry_when_model_is_the_bare_prefix(
    tmp_path: Path,
) -> None:
    """`model = "ansina/"` has no model id after the prefix — the same "empty
    means nothing to derive" discipline every other optional field here uses,
    rather than emitting a `models: {"": {}}` entry.
    """
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        provider_base_url="https://litellm.example.com/v1",
        model="ansina/",
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    rendered = render_opencode_config(settings)

    assert "models" not in rendered["provider"]["ansina"]


def test_render_is_deterministic_across_repeated_calls(tmp_path: Path) -> None:
    """`render_opencode_config` is called fresh on every preflight/spawn (never
    written once and reused) — two calls against the same settings must
    produce identical output, including for a model that previously had a
    different setting value, proving no caller can observe a stale rendering.
    """
    first_settings = _settings(tmp_path, webfetch="deny")
    second_settings = _settings(tmp_path, webfetch="allow")

    assert render_opencode_config(second_settings)["permission"]["webfetch"] == (
        "allow"
    )
    assert render_opencode_config(first_settings) == render_opencode_config(
        first_settings
    )


# --- [opencode.mcp.<name>] / issue #92 --------------------------------------------


def _mcp_settings(tmp_path: Path, mcp: dict[str, Any], **permission: Any) -> Settings:
    opencode = OpencodeSettings.model_validate(
        {
            "enabled": True,
            "workspace_dir": tmp_path / "workspace",
            "mcp": mcp,
            "permission": OpencodePermissionSettings(**permission),
        }
    )
    return Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)


_LOCAL = {
    "type": "local",
    "command": ["multica-mcp", "--stdio"],
    "environment": {"MULTICA_TOKEN": "{env:MULTICA_TOKEN}", "LOG_LEVEL": "info"},
}
_REMOTE = {"type": "remote", "url": "https://mcp.example.test/sse"}


def test_render_omits_mcp_block_and_rules_when_none_is_configured(
    tmp_path: Path,
) -> None:
    rendered = render_opencode_config(_mcp_settings(tmp_path, {}))

    assert "mcp" not in rendered
    assert not [key for key in rendered["permission"] if key.endswith("_*")]
    assert "execute" not in rendered["permission"]


def test_render_emits_servers_verbatim_in_opencodes_own_shape(tmp_path: Path) -> None:
    rendered = render_opencode_config(
        _mcp_settings(tmp_path, {"multica": _LOCAL, "gh": _REMOTE})
    )

    assert rendered["mcp"] == {
        "multica": {
            "type": "local",
            "command": ["multica-mcp", "--stdio"],
            "enabled": True,
            "environment": {
                "MULTICA_TOKEN": "{env:MULTICA_TOKEN}",
                "LOG_LEVEL": "info",
            },
        },
        "gh": {
            "type": "remote",
            "url": "https://mcp.example.test/sse",
            "enabled": True,
        },
    }
    assert list(rendered["mcp"]) == ["multica", "gh"]


def test_render_mcp_block_sits_between_provider_and_permission(tmp_path: Path) -> None:
    settings = Settings(
        telemetry=TelemetrySettings(enabled=True),
        opencode=OpencodeSettings.model_validate(
            {
                "enabled": True,
                "workspace_dir": tmp_path / "workspace",
                "provider_base_url": "https://gw.example.test/v1",
                "mcp": {"multica": _LOCAL},
            }
        ),
    )

    assert list(render_opencode_config(settings)) == [
        "$schema",
        "provider",
        "mcp",
        "permission",
    ]


def test_render_allows_each_enabled_servers_tools_and_nothing_else(
    tmp_path: Path,
) -> None:
    settings = _mcp_settings(tmp_path, {"multica": _LOCAL, "gh": _REMOTE})

    permission = render_opencode_config(settings)["permission"]

    assert permission["multica_*"] == "allow"
    assert permission["gh_*"] == "allow"
    assert permission["*"] == "deny"
    assert "other_*" not in permission


def test_render_allows_execute_once_before_the_server_rules(tmp_path: Path) -> None:
    """OpenCode offers MCP tools only through Code Mode's `execute`, which the
    deny floor otherwise hides (found on a real v2.1.4 with a real model).
    """
    settings = _mcp_settings(tmp_path, {"multica": _LOCAL, "gh": _REMOTE})

    keys = list(render_opencode_config(settings)["permission"])

    assert render_opencode_config(settings)["permission"]["execute"] == "allow"
    assert keys.count("execute") == 1
    assert keys.index("execute") < keys.index("multica_*") < keys.index("gh_*")


def test_render_disabled_server_is_emitted_but_allowed_nothing(tmp_path: Path) -> None:
    settings = _mcp_settings(
        tmp_path, {"multica": {**_LOCAL, "enabled": False}, "gh": _REMOTE}
    )

    rendered = render_opencode_config(settings)

    assert rendered["mcp"]["multica"]["enabled"] is False
    assert "multica_*" not in rendered["permission"]
    assert rendered["permission"]["gh_*"] == "allow"


def test_render_allows_nothing_when_every_server_is_disabled(tmp_path: Path) -> None:
    settings = _mcp_settings(tmp_path, {"multica": {**_LOCAL, "enabled": False}})

    permission = render_opencode_config(settings)["permission"]

    assert "execute" not in permission
    assert "multica_*" not in permission


def test_render_mcp_rules_come_before_additional_so_a_deny_there_wins(
    tmp_path: Path,
) -> None:
    settings = _mcp_settings(
        tmp_path,
        {"multica": _LOCAL},
        additional={"multica_delete*": "deny", "execute": "deny"},
    )

    permission = render_opencode_config(settings)["permission"]

    assert list(permission)[-1] == "multica_delete*"
    # `additional` re-sets `execute` in place: the operator's deny replaces the allow.
    assert permission["execute"] == "deny"


def test_render_mcp_output_holds_no_secret_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The variable's *value* exists in the process environment; the serialized
    config must name the variable and nothing more.
    """
    monkeypatch.setenv("MULTICA_TOKEN", "s3cr3t-value-0123456789abcdef")
    settings = _mcp_settings(tmp_path, {"multica": _LOCAL})

    rendered_json = json.dumps(render_opencode_config(settings))

    assert "s3cr3t-value-0123456789abcdef" not in rendered_json
    assert "{env:MULTICA_TOKEN}" in rendered_json
    assert redact(rendered_json) == rendered_json


def test_render_with_mcp_is_deterministic(tmp_path: Path) -> None:
    settings = _mcp_settings(tmp_path, {"multica": _LOCAL, "gh": _REMOTE})

    assert json.dumps(render_opencode_config(settings)) == json.dumps(
        render_opencode_config(settings)
    )


def test_a_rendered_mcp_allow_is_not_looser_than_configured(tmp_path: Path) -> None:
    """The server-side permission check must not read Ansina's own MCP allow rule
    as a loosening: the rules it reports back are the ones we rendered.
    """
    settings = _mcp_settings(tmp_path, {"multica": _LOCAL})
    effective = [
        {
            "action": "shell" if key == "bash" else key,
            "resource": glob,
            "effect": effect,
        }
        for key, value in render_opencode_config(settings)["permission"].items()
        for glob, effect in (
            value.items() if isinstance(value, dict) else [("*", value)]
        )
    ]

    assert find_looser_than_configured(settings, effective) == []


def test_render_emits_remote_headers_verbatim_as_templates(tmp_path: Path) -> None:
    remote = {
        **_REMOTE,
        "headers": {"Authorization": "Bearer {env:MULTICA_TOKEN}", "X-Team": "ops"},
    }

    rendered = render_opencode_config(_mcp_settings(tmp_path, {"multica": remote}))

    assert rendered["mcp"]["multica"] == {
        "type": "remote",
        "url": "https://mcp.example.test/sse",
        "enabled": True,
        "headers": {"Authorization": "Bearer {env:MULTICA_TOKEN}", "X-Team": "ops"},
    }
