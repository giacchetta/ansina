from __future__ import annotations

import base64
import copy
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from ansina.config.settings import OpencodeSettings, Settings, TelemetrySettings
from ansina.opencode.permission_check import (
    ConfigReadError,
    _configured_rules,
    _scan_for_ask,
    check_server_permissions,
    effective_permission_rules,
    fetch_config_documents,
    find_looser_than_configured,
)

# A real OpenCode v2.1.4 config-document list (a `debug config` capture, with only the
# host path of the `directory` entry scrubbed) for the default rendered config. The
# supervised server's `GET /api/config` answers this same shape (a bare JSON list of
# documents, each `info.permissions` an ordered `{action, resource, effect}` list).
_REAL_CONFIG: list[Any] = json.loads(
    (Path(__file__).parent / "fixtures" / "debug_config_v2.json").read_text()
)
_PASSWORD = "pw-test"


def _real_capture() -> list[Any]:
    return copy.deepcopy(_REAL_CONFIG)


def _managed_layer(*rules: dict[str, str]) -> dict[str, Any]:
    """A synthetic document appended after the real capture: documents are reported
    lowest-precedence first, so this is where a managed layer sits.
    """
    return {"type": "document", "info": {"permissions": list(rules)}}


def _rule(action: str, resource: str, effect: str) -> dict[str, str]:
    return {"action": action, "resource": resource, "effect": effect}


def _settings(tmp_path: Path, **opencode_kwargs: Any) -> Settings:
    opencode = OpencodeSettings(
        enabled=True, workspace_dir=tmp_path / "workspace", **opencode_kwargs
    )
    return Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)


# --- a real loopback server standing in for the supervised `opencode serve` --------


class _ConfigServer:
    """Answers `GET /api/config` with whatever `status`/`body` it is told to."""

    def __init__(self) -> None:
        self.status = 200
        self.body: bytes = json.dumps(_real_capture()).encode()
        self.seen_auth: str | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.seen_auth = self.headers.get("Authorization")
                self.send_response(outer.status)
                self.end_headers()
                self.wfile.write(outer.body)

            def log_message(self, *_args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def config_server() -> Iterator[_ConfigServer]:
    server = _ConfigServer()
    yield server
    server.close()


def _check(tmp_path: Path, server: _ConfigServer) -> list[str]:
    return check_server_permissions(_settings(tmp_path), server.port, _PASSWORD)


# --- check_server_permissions: the fail-closed decision ---------------------------


def test_the_real_capture_passes(tmp_path: Path, config_server: _ConfigServer) -> None:
    """The normal config: what a real v2 binary reports for the default rendered
    config is accepted (and so proves the check compares like with like).
    """
    assert _check(tmp_path, config_server) == []


def test_the_password_is_sent_as_basic_auth(
    tmp_path: Path, config_server: _ConfigServer
) -> None:
    _check(tmp_path, config_server)

    expected = base64.b64encode(f"opencode:{_PASSWORD}".encode()).decode()
    assert config_server.seen_auth == f"Basic {expected}"


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        (_rule("shell", "curl *", "allow"), "shell 'curl *' allowed"),
        (_rule("webfetch", "*", "allow"), "webfetch '*' allowed"),
        (_rule("external_directory", "*", "allow"), "external_directory '*' allowed"),
        (_rule("*", "*", "allow"), "* '*' allowed"),
        (_rule("shell", "*", "allow"), "shell '*' allowed"),
    ],
)
def test_a_loosened_managed_layer_is_refused(
    tmp_path: Path, config_server: _ConfigServer, rule: dict[str, str], expected: str
) -> None:
    config_server.body = json.dumps([*_real_capture(), _managed_layer(rule)]).encode()

    problems = _check(tmp_path, config_server)

    assert any(expected in problem for problem in problems)


def test_a_layer_that_only_tightens_or_repeats_is_accepted(
    tmp_path: Path, config_server: _ConfigServer
) -> None:
    layer = _managed_layer(
        _rule("read", "*", "deny"),
        _rule("shell", "ls*", "deny"),
        _rule("read", "*", "allow"),
    )
    config_server.body = json.dumps([*_real_capture(), layer]).encode()

    assert _check(tmp_path, config_server) == []


def test_a_loosening_that_a_later_rule_overrides_is_accepted(
    tmp_path: Path, config_server: _ConfigServer
) -> None:
    """Last match wins: a lower layer's `allow` that ours re-denies afterwards is not
    effective looseness.
    """
    documents = [_managed_layer(_rule("webfetch", "*", "allow")), *_real_capture()]
    config_server.body = json.dumps(documents).encode()

    assert _check(tmp_path, config_server) == []


def test_a_literal_ask_is_refused_wherever_it_sits(
    tmp_path: Path, config_server: _ConfigServer
) -> None:
    documents = [_managed_layer(_rule("read", "*", "ask")), *_real_capture()]
    config_server.body = json.dumps(documents).encode()

    assert any("permissions[0].effect" in p for p in _check(tmp_path, config_server))


def test_well_formed_rules_are_still_compared_beside_malformed_ones(
    tmp_path: Path, config_server: _ConfigServer
) -> None:
    layer = {
        "type": "document",
        "info": {
            "permissions": [
                "junk",
                {"action": "webfetch"},
                _rule("webfetch", "*", "allow"),
            ]
        },
    }
    config_server.body = json.dumps([*_real_capture(), layer]).encode()

    assert any("webfetch" in p for p in _check(tmp_path, config_server))


@pytest.mark.parametrize(
    "documents",
    [
        [],
        [{"type": "directory", "path": "/x"}],
        [{"type": "document"}],
        [{"type": "document", "info": "not-an-object"}],
        [{"type": "document", "info": {"permissions": {"not": "a list"}}}],
        [{"type": "document", "info": {"permissions": []}}],
        ["not-a-document", 3, None],
    ],
)
def test_a_response_with_no_rules_is_refused(
    tmp_path: Path, config_server: _ConfigServer, documents: list[Any]
) -> None:
    """Fails closed: Ansina's own config always carries rules (a `*` deny floor), so
    an answer with none is not the one expected.
    """
    config_server.body = json.dumps(documents).encode()

    assert _check(tmp_path, config_server) == [
        "GET /api/config reports no permission rules"
    ]


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (500, b"{}", "answered 500"),
        (401, b"{}", "answered 401"),
        (200, b"<html>not json", "did not return JSON"),
        (200, b'{"not": "a list"}', "did not return a list of config documents"),
    ],
)
def test_an_unreadable_response_is_refused(
    tmp_path: Path,
    config_server: _ConfigServer,
    status: int,
    body: bytes,
    reason: str,
) -> None:
    config_server.status = status
    config_server.body = body

    problems = _check(tmp_path, config_server)

    assert len(problems) == 1 and reason in problems[0]


def test_an_unreachable_server_is_refused(tmp_path: Path) -> None:
    server = _ConfigServer()
    port = server.port
    server.close()

    problems = check_server_permissions(_settings(tmp_path), port, _PASSWORD)

    assert problems == ["GET /api/config could not be reached"]


def test_fetch_raises_a_specific_error_for_each_failure(
    config_server: _ConfigServer,
) -> None:
    config_server.status = 503

    with pytest.raises(ConfigReadError, match="answered 503"):
        fetch_config_documents(config_server.port, _PASSWORD, timeout_seconds=2.0)


# --- the rule helpers --------------------------------------------------------------


def test_configured_rules_equal_the_real_capture(tmp_path: Path) -> None:
    """Pins `_configured_rules` (incl. the `bash` -> `shell` rename and the emission
    order) to what a real v2 binary reports back for the same config, so a drift on
    either side fails here rather than as a silent no-op check.
    """
    reported = [
        (r["action"], r["resource"], r["effect"])
        for document in _REAL_CONFIG
        for r in document.get("info", {}).get("permissions", [])
    ]

    assert [tuple(r) for r in _configured_rules(_settings(tmp_path))] == reported


def test_effective_permission_rules_concatenates_documents_in_order() -> None:
    documents = [
        {"info": {"permissions": [1, 2]}},
        "skip",
        {"info": {"permissions": [3]}},
    ]

    assert effective_permission_rules(documents) == [1, 2, 3]


def test_scan_for_ask_finds_a_nested_ask_value() -> None:
    structure = {"bash": {"*": "deny", "git *": "ask"}, "read": "allow"}

    assert _scan_for_ask(structure, "") == ["bash.git *"]


def test_scan_for_ask_recurses_into_lists_at_any_depth() -> None:
    structure = {
        "permissions": [
            {"effect": "allow"},
            {"effect": "ask"},
            [{"nested": ["deny", "ask"]}],
        ]
    }

    assert _scan_for_ask(structure, "") == [
        "permissions[1].effect",
        "permissions[2][0].nested[1]",
    ]


def test_scan_for_ask_returns_empty_for_a_clean_structure() -> None:
    assert _scan_for_ask({"bash": {"*": "deny"}, "read": "allow"}, "") == []


def test_scan_for_ask_ignores_a_non_string_non_container_leaf_value() -> None:
    assert _scan_for_ask(True, "doom_loop") == []
    assert _scan_for_ask(3, "some_count") == []
    assert _scan_for_ask(None, "unset") == []


def test_find_looser_than_configured_is_empty_for_an_empty_rule_list(
    tmp_path: Path,
) -> None:
    assert find_looser_than_configured(_settings(tmp_path), []) == []


def test_find_looser_than_configured_flags_an_allow_where_configured_deny(
    tmp_path: Path,
) -> None:
    offending = find_looser_than_configured(
        _settings(tmp_path), [_rule("webfetch", "*", "allow")]
    )

    assert offending == ["webfetch '*' allowed (configured deny)"]


def test_find_looser_than_configured_ignores_an_allow_where_configured_allow(
    tmp_path: Path,
) -> None:
    assert (
        find_looser_than_configured(_settings(tmp_path), [_rule("read", "*", "allow")])
        == []
    )
