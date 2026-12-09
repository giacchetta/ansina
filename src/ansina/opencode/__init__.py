"""OpenCode as Ansina's confined executor ("Hands"). Issue #74 shipped the
foundation: confined workspace provisioning, generated per-run config, an allow-list
child environment, and a logged-skip preflight. The executor is
`OpencodeHttpRunner` (issue #89), which drives the one `opencode serve` Ansina
supervises (`OpencodeServer`, issues #88/#107); `build_opencode_service` returns it on
a clean preflight pass.

The only `opencode` processes this package starts are `opencode --version` (the
preflight) and that one supervised `opencode serve`. Every other `opencode` command
(`run`, `debug config`) is routed through OpenCode's own auto-started background
service, a process Ansina does not own and cannot stop, so none is ever invoked
(issue #107). `ps` is also run here (`ansina.opencode.proctree`) to snapshot and
verify the server's process tree.

This is where the "the daemon itself never shells out" invariant
(`heart.eval.provenance`'s own module docstring, already narrowed to
`ansina.dev`-at-boot — see `ansina.process.handles`'s own module docstring) is
narrowed a second, differently-shaped way, named here rather than left implicit:
`ansina.opencode` may run the supervised server and the `ps` lookups around it, at
runtime, confined to this package only.
"""

from ansina.opencode.config import render_opencode_config
from ansina.opencode.end_of_day import (
    DayCloser,
    DayCloserFactory,
    build_day_closer,
)
from ansina.opencode.env import build_opencode_env
from ansina.opencode.events import (
    CompactOutcome,
    RunEvent,
    RunEventType,
    RunOutcome,
    RunRequest,
    RunStatus,
)
from ansina.opencode.http_runner import OpencodeHttpRunner
from ansina.opencode.interventions import (
    OpencodeAction,
    build_nudge_request,
    build_retry_request,
)
from ansina.opencode.preflight import build_opencode_service
from ansina.opencode.repository import OpencodeRun, OpencodeRunRepository
from ansina.opencode.runner import AgentRunner
from ansina.opencode.server import (
    OpencodeServer,
    OpencodeServerFactory,
    build_opencode_server,
)
from ansina.opencode.service import (
    OpencodeRunService,
    OpencodeRunServiceFactory,
    RecentOutcomeCounts,
    RunningRunSnapshot,
    build_opencode_run_service,
)
from ansina.opencode.telemetry import (
    OpencodeTelemetryWriter,
    build_opencode_telemetry_writer,
)
from ansina.opencode.workspace import ensure_workspace, isolated_home

# Deliberately does *not* re-export `preflight`/`OpencodePreflightResult` from
# `ansina.opencode.preflight` — a name collision waiting to happen, since that
# submodule's own public function is also named `preflight`. Binding it here
# (`from ansina.opencode.preflight import preflight`) would rebind this
# package's own `preflight` *attribute* from the submodule to the function,
# breaking any later `import ansina.opencode.preflight` anywhere else in the
# codebase (confirmed empirically — Python's dotted-import machinery resolves
# `import a.b.c` through attribute access on `a.b`, not a direct `sys.modules`
# lookup, so the shadowing is real, not merely cosmetic). `ansina.dev`'s own
# `__init__.py` already avoids this for the identical reason: it re-exports
# `build_vector_sidecar` from `vector.py`, never that module's own `preflight`/
# `PreflightResult`. A caller that needs either imports them from
# `ansina.opencode.preflight` directly, the same way
# `tests/unit/dev/test_vector.py` imports `ansina.dev.vector`'s own `preflight`.
# `runner`/`events`/`telemetry` carry no such risk — none of those submodules'
# own names collide with anything this file re-exports from them, and `telemetry
# .py` (issue #76) has no `ansina.heart` dependency chain to worry about either
# (unlike `ansina.telemetry.sampler`, which is why *that* package's own
# `__init__` leaves `sampler.py` out — see its module docstring). `repository.py`/
# `service.py` (issue #77) carry the identical no-cycle, no-name-collision shape —
# `ansina.opencode.service` imports `ansina.heart.tick.loop`'s own `TickController`
# at no point (unlike `ansina.telemetry.sampler`), so re-exporting it eagerly here
# is safe. `interventions.py` (issue #79) carries the identical shape — it imports
# only `ansina.opencode.events`/`ansina.opencode.repository`, never `ansina.heart`
# at module scope (`OpencodeInterventionStatus`, which it journals against, lives
# in `ansina.heart.journal`, imported from *that* module only under
# `TYPE_CHECKING`).
__all__ = [
    "AgentRunner",
    "CompactOutcome",
    "DayCloser",
    "DayCloserFactory",
    "OpencodeAction",
    "OpencodeHttpRunner",
    "OpencodeRun",
    "OpencodeRunRepository",
    "OpencodeRunService",
    "OpencodeRunServiceFactory",
    "OpencodeServer",
    "OpencodeServerFactory",
    "OpencodeTelemetryWriter",
    "RecentOutcomeCounts",
    "RunEvent",
    "RunEventType",
    "RunOutcome",
    "RunRequest",
    "RunStatus",
    "RunningRunSnapshot",
    "build_day_closer",
    "build_nudge_request",
    "build_opencode_env",
    "build_opencode_run_service",
    "build_opencode_server",
    "build_opencode_service",
    "build_opencode_telemetry_writer",
    "build_retry_request",
    "ensure_workspace",
    "isolated_home",
    "render_opencode_config",
]
