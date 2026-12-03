"""Is the supervised server's *effective* permission config no looser than what
Ansina rendered? (issue #107; the logic moved here from `preflight`, which used to
ask `the server`.)

Why it reads `GET /api/config` from the server Ansina itself supervises rather than
shelling out: `the server` (like `opencode run`) goes through OpenCode's
auto-started background service, one per `HOME` on a fixed port, which resolves its
config once at its first spawn, outlives Ansina, and was never ours to stop. Reading
the config from our own server verifies the very process that runs the work, with no
second process involved. It answers the same list of config-source documents (lowest
precedence first; each `info.permissions` an ordered `{action, resource, effect}`
list, last matching rule wins), pinned against real v2.1.4 captures in
`tests/unit/opencode/fixtures/`.

**Fails closed**: anything short of a clean read that proves the config is no looser
(an unreadable or malformed response, no rules reported at all, an `ask`, an allow
where Ansina configured a deny) is returned as a problem, and the caller refuses the
server. Ansina's own rendered config always carries rules (a `"*": "deny"` floor), so
"no rules" can only mean the answer is not the one expected.
"""

from __future__ import annotations

import base64
import http.client
import json
from collections.abc import Sequence
from fnmatch import fnmatchcase
from typing import Any, NamedTuple

from ansina.config.settings import Settings
from ansina.opencode.config import render_opencode_config

_CONFIG_PATH = "/api/config"
_USERNAME = "opencode"
_LOOPBACK_HOST = "127.0.0.1"


class ConfigReadError(Exception):
    """The server's config could not be read as a document list; the message is the
    specific, operator-readable reason.
    """


class _Rule(NamedTuple):
    action: str
    resource: str
    effect: str


# Ansina's own `bash` permission key is OpenCode v2's `shell` action in the rule
# list `the server` reports (verified against a real capture, see
# `tests/unit/opencode/fixtures/debug_config_v2.json`); every other key this
# module renders keeps its name.
_ACTION_RENAMES = {"bash": "shell"}


def _scan_for_ask(value: Any, path: str) -> list[str]:  # noqa: ANN401
    """Recursively walks a resolved permission structure (scalars, objects and
    lists, at any depth) looking for a literal `"ask"` anywhere — a headless
    `--auto` run has nobody to answer a prompt, so even one surviving `"ask"`
    (e.g. from a global config layer this module's own `HOME` redirect didn't
    reach) would hang a real run until its timeout.
    """
    if isinstance(value, str):
        return [path] if value == "ask" else []
    if isinstance(value, dict):
        found: list[str] = []
        for key, nested in value.items():
            found.extend(_scan_for_ask(nested, f"{path}.{key}" if path else str(key)))
        return found
    if isinstance(value, list):
        found = []
        for index, nested in enumerate(value):
            found.extend(_scan_for_ask(nested, f"{path}[{index}]"))
        return found
    return []


def _configured_rules(settings: Settings) -> list[_Rule]:
    """What this module itself rendered, flattened into the same ordered
    `(action, resource, effect)` rule list OpenCode reports back. Emission
    order is preserved exactly (`"*"` floor, allowlist, denylist last — see
    `ansina.opencode.config`), because last-match-wins makes it the contract.
    """
    rules: list[_Rule] = []
    for key, value in render_opencode_config(settings)["permission"].items():
        action = _ACTION_RENAMES.get(key, key)
        if isinstance(value, dict):
            rules.extend(_Rule(action, glob, effect) for glob, effect in value.items())
        else:
            rules.append(_Rule(action, "*", value))
    return rules


def _effective_rules(effective: list[Any]) -> list[_Rule]:
    """The well-formed entries of `effective`, in order. A malformed entry is
    left out of the comparison here (it is still seen by `_scan_for_ask`).
    """
    rules: list[_Rule] = []
    for entry in effective:
        if not isinstance(entry, dict):
            continue
        action, resource, effect = (
            entry.get("action"),
            entry.get("resource"),
            entry.get("effect"),
        )
        if (
            isinstance(action, str)
            and isinstance(resource, str)
            and isinstance(effect, str)
        ):
            rules.append(_Rule(action, resource, effect))
    return rules


def _decide(rules: Sequence[_Rule], action: str, resource: str) -> str | None:
    """The effect of the *last* rule matching `(action, resource)`, or `None`."""
    decision: str | None = None
    for rule in rules:
        if fnmatchcase(action, rule.action) and fnmatchcase(resource, rule.resource):
            decision = rule.effect
    return decision


def find_looser_than_configured(settings: Settings, effective: list[Any]) -> list[str]:
    """Two checks over the *effective* ordered rule list `the server`
    reports (every document's `info.permissions`, concatenated in the order
    OpenCode reports them — lowest to highest precedence, so later wins, the
    same as within one document): (1) no `"ask"` anywhere, at any depth
    (`_scan_for_ask`); (2) nothing the configured rules deny is allowed by the
    effective ones. (2) is evaluated by probing every `(action, resource)`
    pair named by either rule list — each rule's own pattern text stands in
    for a concrete resource — with last-match-wins `fnmatch` semantics on both
    sides, so a managed layer appending `shell curl * allow` (or a blanket
    `* * allow`) after ours is caught wherever it sits in the list.
    """
    offending = [f"ask at permissions{path}" for path in _scan_for_ask(effective, "")]
    configured = _configured_rules(settings)
    actual = _effective_rules(effective)
    probes = dict.fromkeys(
        (rule.action, rule.resource) for rule in (*configured, *actual)
    )
    for action, resource in probes:
        if (
            _decide(actual, action, resource) == "allow"
            and _decide(configured, action, resource) == "deny"
        ):
            offending.append(f"{action} {resource!r} allowed (configured deny)")
    return offending


def fetch_config_documents(
    port: int, password: str, *, timeout_seconds: float
) -> list[Any]:
    """`GET /api/config` on the supervised server (loopback, basic auth).

    Raises `ConfigReadError` for a connection failure, a non-200 answer, a body
    that is not JSON, or JSON that is not a list of documents.
    """
    token = base64.b64encode(f"{_USERNAME}:{password}".encode()).decode()
    connection = http.client.HTTPConnection(
        _LOOPBACK_HOST, port, timeout=timeout_seconds
    )
    try:
        connection.request(
            "GET", _CONFIG_PATH, headers={"Authorization": f"Basic {token}"}
        )
        response = connection.getresponse()
        body = response.read()
    except OSError, http.client.HTTPException:
        raise ConfigReadError(f"GET {_CONFIG_PATH} could not be reached") from None
    finally:
        connection.close()
    if response.status != 200:
        raise ConfigReadError(f"GET {_CONFIG_PATH} answered {response.status}")
    try:
        documents = json.loads(body)
    except ValueError:
        raise ConfigReadError(f"GET {_CONFIG_PATH} did not return JSON") from None
    if not isinstance(documents, list):
        raise ConfigReadError(
            f"GET {_CONFIG_PATH} did not return a list of config documents"
        )
    return documents


def effective_permission_rules(documents: Sequence[Any]) -> list[Any]:
    """Every document's `info.permissions`, concatenated in report order."""
    rules: list[Any] = []
    for document in documents:
        info = document.get("info") if isinstance(document, dict) else None
        permissions = info.get("permissions") if isinstance(info, dict) else None
        if isinstance(permissions, list):
            rules.extend(permissions)
    return rules


def check_server_permissions(settings: Settings, port: int, password: str) -> list[str]:
    """Empty when the server's effective permissions are provably no looser than
    configured; otherwise the reasons to refuse it (see the module docstring on
    failing closed).
    """
    try:
        documents = fetch_config_documents(
            port, password, timeout_seconds=settings.opencode.preflight_timeout_seconds
        )
    except ConfigReadError as exc:
        return [str(exc)]
    rules = effective_permission_rules(documents)
    if not rules:
        return [f"GET {_CONFIG_PATH} reports no permission rules"]
    return find_looser_than_configured(settings, rules)
