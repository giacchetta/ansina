"""Preflight checks for the OpenCode child, and `build_opencode_service` — the
`None`-when-off factory that is the real `ansina.opencode` entry point. See
issue #74 (the checks themselves) and issue #75 (the runner they gate).

No executor is spawned by `preflight()` itself, in this issue or the next —
it only ever confirms the child *could* run (`opencode --version`, `opencode
debug config`); `OpencodeCliRunner.run()` (`ansina.opencode.runner`, issue
#75) is the first thing that actually spawns a real `opencode` process to do
work, and `build_opencode_service` below is what hands a caller one, already
wired to the preflight-resolved `opencode_path` — a failed preflight still
means `None`, the same shape it always has. `preflight()` itself does call
out to the real binary twice — the first module in this codebase to shell out
from outside `ansina.dev`'s boot-time exception or `heart.eval`'s dev-tooling
boundary; see `ansina.opencode`'s own module docstring for the further-
widened invariant issue #75 introduces for the actual runner.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, NamedTuple, Protocol

from ansina.config.settings import Settings
from ansina.logging import get_logger
from ansina.opencode.config import render_opencode_config
from ansina.opencode.env import build_opencode_env
from ansina.opencode.http_runner import OpencodeHttpRunner
from ansina.opencode.runner import AgentRunner, OpencodeCliRunner
from ansina.opencode.workspace import ensure_workspace

logger = get_logger(__name__)


class VersionRunner(Protocol):
    """The exact slice of `subprocess.run` this module calls — mirrors
    `ansina.dev.vector.ValidateRunner`'s own narrow-slice-of-the-stdlib shape,
    so the unit suite injects a fake with no real `opencode` binary.
    """

    def __call__(
        self,
        args: Sequence[str],
        *,
        env: dict[str, str],
        capture_output: bool,
        text: bool,
        timeout: float,
        check: bool,
    ) -> subprocess.CompletedProcess[str]: ...


@dataclass(frozen=True, slots=True)
class OpencodePreflightResult:
    """Exactly one of the two fields is set, never both, never neither:
    `opencode_path` on a clean pass through every check, `skip_reason` the
    moment any one check fails — mirrors `ansina.dev.vector.PreflightResult`.
    """

    opencode_path: str | None
    skip_reason: str | None


def _skip(reason: str) -> OpencodePreflightResult:
    logger.warning("opencode: not started", extra={"reason": reason})
    return OpencodePreflightResult(opencode_path=None, skip_reason=reason)


class _Rule(NamedTuple):
    action: str
    resource: str
    effect: str


# Ansina's own `bash` permission key is OpenCode v2's `shell` action in the rule
# list `opencode debug config` reports (verified against a real capture, see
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


def _find_looser_than_configured(settings: Settings, effective: list[Any]) -> list[str]:
    """Two checks over the *effective* ordered rule list `opencode debug config`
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


def _resolve_effective_permission(
    settings: Settings, opencode_path: str, *, runner: VersionRunner
) -> list[Any] | None:
    """`opencode debug config` prints OpenCode's own fully merged configuration
    as a JSON **list of config-source documents** (`{"type": "directory", ...}`
    and `{"type": "document", "info": {"permissions": [...]}}`, lowest
    precedence first — remote, global, project, `OPENCODE_CONFIG_CONTENT`,
    managed, ...). Each `info.permissions` is an ordered rule list of
    `{"action", "resource", "effect"}` where the last matching rule wins.
    Returns every document's rules concatenated in report order, or `None` when
    the check cannot run — the command fails, its output isn't a document
    list, or no document carries any rules. That is logged with a specific
    line and skips only this check: it exists to catch an *extra* source of
    looseness beyond what this module controls, so a version with no `debug
    config` subcommand must not take down an otherwise-healthy preflight. A
    successful read is never best-effort: any mismatch is a refusal.
    """
    try:
        completed = runner(
            [opencode_path, "debug", "config"],
            env=build_opencode_env(settings),
            capture_output=True,
            text=True,
            timeout=settings.opencode.preflight_timeout_seconds,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        _check_not_run("opencode debug config failed to run")
        return None
    if completed.returncode != 0:
        _check_not_run(f"opencode debug config exited {completed.returncode}")
        return None
    try:
        resolved = json.loads(completed.stdout)
    except json.JSONDecodeError:
        _check_not_run("opencode debug config output is not JSON")
        return None
    if not isinstance(resolved, list):
        _check_not_run("opencode debug config output is not a list of config documents")
        return None
    rules: list[Any] = []
    for document in resolved:
        info = document.get("info") if isinstance(document, dict) else None
        permissions = info.get("permissions") if isinstance(info, dict) else None
        if isinstance(permissions, list):
            rules.extend(permissions)
    if not rules:
        _check_not_run("opencode debug config reports no permission rules")
        return None
    return rules


def _check_not_run(reason: str) -> None:
    logger.warning(
        "opencode: effective-permission check not run",
        extra={"reason": reason},
    )


def preflight(
    settings: Settings, *, runner: VersionRunner = subprocess.run
) -> OpencodePreflightResult:
    """Logged-skip checks, cheapest first, each with its own specific log
    line — "a shipper with nothing to ship is worse than no shipper"
    (`ansina.dev.vector.preflight`'s own reasoning) extends here too: an
    executor Ansina can't observe is worse than no executor at all.

    That reasoning is also enforced at boot, unconditionally, by
    `Settings._refuse_unobserved_executor` — so the `telemetry.enabled` check
    below is unreachable through any real `Settings` tree. It is kept anyway,
    as explicit defense in depth (named in this issue's own AC), in case a
    future caller ever constructs `OpencodeSettings` outside `Settings`'s own
    validation.
    """
    opencode = settings.opencode
    if not opencode.enabled:
        return _skip("opencode.enabled is false — nothing to preflight")

    if not settings.telemetry.enabled:
        return _skip("telemetry.enabled is false — an unobserved executor is refused")

    opencode_path = shutil.which(opencode.binary)
    if opencode_path is None:
        return _skip(f"opencode binary {opencode.binary!r} not found on PATH")

    if opencode.required_version_prefix:
        try:
            completed = runner(
                [opencode_path, "--version"],
                env=build_opencode_env(settings),
                capture_output=True,
                text=True,
                timeout=opencode.preflight_timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _skip(f"opencode --version failed to run: {exc}")
        # A raw-prefix match against the trimmed output, not a semver
        # comparison, and deliberately not assuming one output shape: OpenCode
        # 1.x prints a bare `"1.19.3"`; 2.x prints `"opencode v2.1.1"` (binary
        # name + a leading `v`) — `OpencodeSettings.required_version_prefix`'s
        # own docstring says so, so the configured prefix is the operator's
        # responsibility to match against whatever their pinned release
        # actually emits, the same way `[dev].vector_binary`'s 0.45.x pin is.
        version = completed.stdout.strip() or completed.stderr.strip()
        if completed.returncode != 0 or not version.startswith(
            opencode.required_version_prefix
        ):
            return _skip(
                f"opencode --version reported {version!r}, which does not "
                f"start with the required {opencode.required_version_prefix!r}"
            )

    workspace = ensure_workspace(settings)
    if workspace is None or not workspace.is_dir():
        # Unreachable in practice via the real `ensure_workspace` once the
        # `opencode.enabled` check above has already passed (it returns
        # `None` only when disabled) — kept as a defensive, never-silently-
        # trust-a-helper check rather than an assumption; the unit suite
        # forces this branch via a monkeypatched `ensure_workspace`.
        return _skip(f"workspace {opencode.workspace_dir} could not be provisioned")

    try:
        json.loads(json.dumps(render_opencode_config(settings)))
    except (TypeError, ValueError) as exc:
        return _skip(f"generated opencode config did not round-trip as JSON: {exc}")

    effective = _resolve_effective_permission(settings, opencode_path, runner=runner)
    if effective is not None:
        offending = _find_looser_than_configured(settings, effective)
        if offending:
            return _skip(
                "effective opencode permissions are looser than configured "
                f"({', '.join(offending)}) — a global or managed OpenCode "
                "config on this host may be merging in above ours"
            )

    return OpencodePreflightResult(opencode_path=opencode_path, skip_reason=None)


def build_opencode_service(
    settings: Settings, *, runner: VersionRunner = subprocess.run
) -> AgentRunner | None:
    """`None` on any failed preflight check — the `build_vector_sidecar`/
    `build_heart_runtime`/`build_brain_provider`/`build_report_storage`
    no-op shape. On a clean pass, the runner `[opencode] runner` selects (issue
    #89): `OpencodeCliRunner` (default), already constructed with the
    preflight-resolved `opencode_path`, or `OpencodeHttpRunner`, which talks to the
    supervised server `create_app` builds separately.
    """
    result = preflight(settings, runner=runner)
    if result.opencode_path is None:
        return None
    if settings.opencode.runner == "http":
        return OpencodeHttpRunner(settings)
    return OpencodeCliRunner(settings, opencode_path=result.opencode_path)
