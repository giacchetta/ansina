"""Mac Mini preflight report (issue #85): runs the daemon's real Vector and OpenCode
`preflight()` functions against this host's actual config and environment and prints
a verdict per check, so a skipped sidecar/executor is a visible answer *before* the
service is (re)started instead of a line in a log.

Run via `scripts/remote-preflight-run.sh` (`make remote-preflight`), never ad hoc: it
must run from the deploy checkout, under `env -i` with only what the service gets
(HOME, PATH and the variables in `.env`), so what it reports is what the service would
do. Run by hand in a normal shell it reports on that shell's environment instead.

Three parts, all read-only (no network, no bucket write; the only side effects are
the directories `preflight()` itself creates, which the service creates on boot too):

1. Required environment variable *names*, set/unset. Values are never printed.
2. A per-check ladder for each of Vector and OpenCode: the cheap, local checks
   `preflight()` runs first, in its order, stopping at the first failure.
3. The real `preflight()` call, which is the authoritative verdict (it also covers
   the version pin, workspace, generated config, `vector validate` and the
   effective-permission re-read), plus every external command it ran and its exit
   code. A ladder failure that the real call missed fails the report.

Exit status: 0 if both pass, 1 if either is skipped, 2 on an invalid config.

Not `pytest`-collected or `mypy`-checked (like every `scripts/*.py`), but `ruff`-clean.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from ansina.config import load_settings
from ansina.config.settings import Settings
from ansina.dev import vector
from ansina.errors import AnsinaError
from ansina.opencode import preflight as opencode_preflight

# Secrets the production profile expects (docs/deploy/mac-mini-production.toml).
_REQUIRED_ENV = (
    "ANSINA_TELEMETRY__S3__ACCESS_KEY_ID",
    "ANSINA_TELEMETRY__S3__SECRET_ACCESS_KEY",
    "ANSINA_BRAIN__API_KEY",
    "ANSINA_OPENCODE__PROVIDER_API_KEY",
)
_OPTIONAL_ENV = (
    "ANSINA_SECURITY__ADMIN_USERNAME",
    "ANSINA_SECURITY__API_TOKEN",
    "ANSINA_SECURITY__ENCRYPTION__KEY",
)

Check = tuple[str, Callable[[], tuple[bool, str]]]


class _RecordingRunner:
    """`subprocess.run` that remembers each call, so the report can show exactly what
    the real preflight executed."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], int | str]] = []

    def __call__(
        self, args: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        try:
            completed: subprocess.CompletedProcess[str] = subprocess.run(
                args,
                **kwargs,  # type: ignore[call-overload]
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.calls.append((list(args), type(exc).__name__))
            raise
        self.calls.append((list(args), completed.returncode))
        return completed


def _row(ok: bool, name: str, detail: str) -> str:
    return f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else "")


def _print_env() -> bool:
    print("Environment (names only, values are never printed):")
    all_required = True
    for name in _REQUIRED_ENV:
        present = bool(os.environ.get(name))
        all_required &= present
        print(f"  {'set  ' if present else 'UNSET'}  {name}")
    for name in _OPTIONAL_ENV:
        print(f"  {'set  ' if os.environ.get(name) else 'unset'}  {name} (optional)")
    return all_required


def _vector_checks(settings: Settings) -> list[Check]:
    telemetry, s3, dev = settings.telemetry, settings.telemetry.s3, settings.dev
    missing = [
        n
        for n, v in (
            ("bucket", s3.bucket),
            ("access_key_id", s3.access_key_id),
            ("secret_access_key", s3.secret_access_key),
        )
        if not v
    ]
    return [
        ("[telemetry] enabled", lambda: (telemetry.enabled, "")),
        (
            "[telemetry.s3] enabled and complete",
            lambda: (s3.enabled and not missing, f"missing: {missing or 'none'}"),
        ),
        (
            f"vector binary {dev.vector_binary!r}",
            lambda: (
                (path := shutil.which(dev.vector_binary)) is not None,
                path or "not found",
            ),
        ),
        (
            f"vector config {dev.vector_config}",
            lambda: (dev.vector_config.is_file(), ""),
        ),
    ]


def _opencode_checks(settings: Settings) -> list[Check]:
    oc = settings.opencode
    return [
        ("[opencode] enabled", lambda: (oc.enabled, "")),
        ("[telemetry] enabled", lambda: (settings.telemetry.enabled, "")),
        (
            f"opencode binary {oc.binary!r}",
            lambda: (
                (path := shutil.which(oc.binary)) is not None,
                path or "not found",
            ),
        ),
    ]


def _report_section(
    title: str,
    checks: list[Check],
    run_real: Callable[[_RecordingRunner], str | None],
) -> bool:
    """Prints one component. Returns True if the real preflight passed."""
    print(f"\n{title}")
    ladder_ok = True
    for name, check in checks:
        ok, detail = check()
        print(_row(ok, name, detail))
        if not ok:
            ladder_ok = False
            break
    runner = _RecordingRunner()
    skip_reason = run_real(runner)
    for argv, code in runner.calls:
        print(f"  ran   {' '.join(argv[:3])} -> exit {code}")
    print(_row(skip_reason is None, "real preflight()", skip_reason or ""))
    if not ladder_ok and skip_reason is None:
        print("  WARN  a ladder check failed but the real preflight passed")
        return False
    return skip_reason is None


def main() -> int:
    try:
        settings = load_settings()
    except AnsinaError as exc:
        print(f"Config is invalid:\n{exc}", file=sys.stderr)
        return 2

    print(f"Preflight in {Path.cwd()}")
    env_ok = _print_env()

    def run_vector(runner: _RecordingRunner) -> str | None:
        return vector.preflight(settings, runner=runner).skip_reason

    def run_opencode(runner: _RecordingRunner) -> str | None:
        return opencode_preflight.preflight(settings, runner=runner).skip_reason

    vector_ok = _report_section(
        "Vector (the telemetry sidecar `ansina --dev` starts)",
        _vector_checks(settings),
        run_vector,
    )
    opencode_ok = _report_section(
        "OpenCode (the Hands executor)",
        _opencode_checks(settings),
        run_opencode,
    )

    print()
    print(f"Vector:   {'PASS' if vector_ok else 'FAIL'}")
    print(f"OpenCode: {'PASS' if opencode_ok else 'FAIL'}")
    if not env_ok:
        print("Required secret(s) above are UNSET: the service would not get them.")
        print("Add them to .env in the deploy checkout, then restart the service.")
    return 0 if vector_ok and opencode_ok else 1


if __name__ == "__main__":
    sys.exit(main())
