"""Stable, machine-readable error taxonomy for Ansina.

Every exception the application raises deliberately (as opposed to letting a
third-party exception bubble up) should subclass :class:`AnsinaError`. The API layer
maps `code` to an HTTP response; log lines and clients can key off `code` without
parsing message text.

Start minimal (see issue #3): add a subclass per failure category as one is actually
needed, rather than pre-inventing a taxonomy no code exercises yet.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar


class AnsinaError(Exception):
    """Base for every deliberately-raised Ansina exception.

    Subclasses must declare their own `code` — the base's `code` exists only so this
    class itself is instantiable, not as a fallback subclasses are meant to inherit
    silently.
    """

    code: ClassVar[str] = "ansina.error"

    def __init__(
        self, message: str, *, details: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self._details: Mapping[str, Any] = dict(details) if details else {}

    def __init_subclass__(cls, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init_subclass__(**kwargs)
        if "code" not in cls.__dict__:
            raise TypeError(
                f"{cls.__name__} must declare its own `code` — it may not inherit "
                f"{cls.__mro__[1].__name__}'s."
            )

    @property
    def details(self) -> Mapping[str, Any]:
        """Structured context, e.g. to merge into a log line or an error response."""
        return self._details


class ConfigurationError(AnsinaError):
    """Configuration failed to load or validate. See `ansina.config.ConfigError`."""

    code: ClassVar[str] = "ansina.config.invalid"


class StorageError(AnsinaError):
    """The SQLite persistence layer failed. See `ansina.storage`."""

    code: ClassVar[str] = "ansina.storage.error"


class HeartError(AnsinaError):
    """The in-process Heart runtime failed. See `ansina.heart`."""

    code: ClassVar[str] = "ansina.heart.error"


class FixtureError(HeartError):
    """A `heart.eval` tick fixture set failed validation. See `ansina.heart.eval`."""

    code: ClassVar[str] = "ansina.heart.fixture_invalid"


class BrainError(AnsinaError):
    """The remote Brain provider failed. See `ansina.brain`.

    Only ever raised at construction/selection time (mirroring `HeartError`'s own
    boot-time subclasses in `ansina.heart.runtime`) — a failure *during* a `stream()`
    call never raises; it surfaces as a terminal `BrainErrorEvent` instead (issue #12).
    """

    code: ClassVar[str] = "ansina.brain.error"


class AuthError(AnsinaError):
    """The RBAC identity/permission layer rejected an operation. See `ansina.auth`."""

    code: ClassVar[str] = "ansina.auth.error"


class TelemetryError(AnsinaError):
    """A telemetry/object-store operation failed. See `ansina.heart.eval.storage`
    (issue #59) — shared here, not kept local to that module, since issue #61's
    telemetry producer and issue #62's Vector-sidecar supervision are expected to
    raise against the same `[telemetry]` config surface.
    """

    code: ClassVar[str] = "ansina.telemetry.error"


class OpencodeError(AnsinaError):
    """The OpenCode-hosted executor ("Hands") failed. See `ansina.opencode`
    (issue #74's foundation, issue #75's `AgentRunner`, `OpencodeHttpRunner`).
    """

    code: ClassVar[str] = "ansina.opencode.error"


class OpencodeUnavailableError(OpencodeError):
    """`OpencodeHttpRunner.run()` was called on a runner with no resolved
    `opencode_path` — in practice unreachable once `build_opencode_service`
    (`ansina.opencode.preflight`) is the only real constructor, since it never
    hands out a runner on a failed preflight; kept as a defensive, never-
    silently-trust-the-caller guard rather than an assumption, the same
    `ansina.opencode.preflight` posture already applies to its own checks.
    """

    code: ClassVar[str] = "ansina.opencode.unavailable"


class OpencodeServerPortInUseError(OpencodeError):
    """`[opencode] server_port` is already bound on loopback when the supervised
    `opencode serve` is about to be spawned — in practice an orphan from an
    earlier run (or an operator's own `opencode serve`). Refused outright, never
    silently reused: reusing it would serve whatever stale config that process
    resolved when it started, which is exactly what supervising the server exists
    to end. Raised and caught inside `ansina.opencode.server.OpencodeServer`
    (logged, `/readyz` `opencode_server` stays `false`), never surfaced through
    a route.
    """

    code: ClassVar[str] = "ansina.opencode.server_port_in_use"


class OpencodeBusyError(OpencodeError):
    """`[opencode] queue_max_depth` would be exceeded by admitting this call.
    Raised synchronously at the top of `OpencodeHttpRunner.run()`, before any
    subprocess is spawned — the one case issue #75's own acceptance criteria
    describe as refused "at the port," the explicit exception to `run()`'s
    otherwise-never-raises-after-invocation rule. Issue #77's
    `ansina.opencode.service.OpencodeRunService.submit()` raises this same
    class at its own, earlier admission-control point (before a row is even
    created in `opencode_runs`) when the service's own backlog
    (`OpencodeRunRepository.count_active()`) is already at
    `queue_max_depth` — mapped to a 429 `problem+json` response by
    `api/problems.py`'s `_STATUS_BY_ERROR_TYPE`, issue #77's own route surface
    being the first to exist to map it from.
    """

    code: ClassVar[str] = "ansina.opencode.busy"


class OpencodeRunFailedError(OpencodeError):
    """A run request was rejected before any subprocess was spawned — today,
    only a `request.prompt` longer than `[opencode] max_prompt_chars`. Raised
    synchronously at the top of `OpencodeHttpRunner.run()`, the same
    admission-control phase `OpencodeBusyError` occupies; once a subprocess is
    actually spawned (or its spawn is attempted), every failure resolves into
    a terminal `RunOutcome` instead (`ansina.opencode.events`), never a raise.
    Issue #77's `OpencodeRunService.submit()` makes the identical
    `max_prompt_chars` check itself, before ever constructing an
    `opencode_runs` row, so a too-long prompt never gets a queued row that
    would just sit there — `api/routes/opencode_runs.py` catches this one
    explicitly and renders the shared `ansina.request.invalid` code (400)
    rather than this class's own `ansina.opencode.run_failed`, matching the
    issue's own AC.
    """

    code: ClassVar[str] = "ansina.opencode.run_failed"


class OpencodeIntakePausedError(OpencodeError):
    """`OpencodeRunService.submit()` was called while intake is paused — the
    service-level kill switch (`POST /opencode/intake/pause`, or a later
    issue's bounded Heart intervention) rather than anything to do with
    `queue_max_depth`/`max_prompt_chars` above. Mapped to 409, not 503: the
    service exists and is otherwise healthy, it is simply not currently
    accepting new work — the same distinction a 503 `CODE_OPENCODE_DISABLED`
    (the service doesn't exist at all) is not shaped to make. See issue #77.
    """

    code: ClassVar[str] = "ansina.opencode.intake_paused"
