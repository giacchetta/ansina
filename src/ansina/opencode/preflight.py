"""Preflight checks for the OpenCode child, and `build_opencode_service` — the
`None`-when-off factory that is the real `ansina.opencode` entry point. See
issue #74 (the checks) and issue #107 (what they no longer do).

`preflight()` confirms, before anything is started, that the child *could* run:
the binary resolves, `opencode --version` matches the pinned prefix, the workspace
exists and the rendered config is valid JSON. It never asks `opencode debug config`:
that command (like `opencode run`) goes through OpenCode's auto-started background
service, a process Ansina does not own and cannot stop. The effective-permission
check lives in `ansina.opencode.permission_check` and runs against the supervised
server once it is up (`ansina.opencode.server`).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from ansina.config.settings import Settings
from ansina.logging import get_logger
from ansina.opencode.config import render_opencode_config
from ansina.opencode.env import build_opencode_env
from ansina.opencode.http_runner import OpencodeHttpRunner
from ansina.opencode.runner import AgentRunner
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

    return OpencodePreflightResult(opencode_path=opencode_path, skip_reason=None)


def build_opencode_service(
    settings: Settings, *, runner: VersionRunner = subprocess.run
) -> AgentRunner | None:
    """`None` on any failed preflight check — the `build_vector_sidecar`/
    `build_heart_runtime`/`build_brain_provider`/`build_report_storage` no-op shape.
    On a clean pass, the `OpencodeHttpRunner`, which talks to the supervised server
    `create_app` builds separately: the HTTP runner is the only runner.
    """
    if preflight(settings, runner=runner).opencode_path is None:
        return None
    return OpencodeHttpRunner(settings)
