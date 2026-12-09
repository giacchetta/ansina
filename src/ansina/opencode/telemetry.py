"""`OpencodeTelemetryWriter` — the event-driven producer for a run's own
lifecycle trace. See issue #76.

The third telemetry *shape* this codebase ships, alongside issue #61's interval
sampler (`ansina.telemetry.sampler.TelemetrySampler`) and log mirror
(`ansina.telemetry.log_mirror.TelemetryLogHandler`): one JSON line per
run-lifecycle event (`submitted`, `started`, each in-run event, a terminal
`completed`/`failed`/`timeout`/`cancelled`, and a reserved `intervention` event
populated by a later issue — no code here emits it yet, the same "leave the
table empty until a real caller needs it" discipline `ansina.opencode.events`'
own `_RAW_TYPE_TO_EVENT_TYPE` already follows) through the exact same generic
`ansina.telemetry.rotation.SpooledRotatingWriter` the other two families reuse,
under its own `file_prefix="opencode"` family.

**This issue is positioned deliberately before the run-submission API**: per the
project owner's own requirement, every OpenCode interaction, issue, and failure
must be telemetried before a run can ever be submitted over HTTP. Like issues
#74/#75, this module ships fully unit-tested and **wired into nothing** —
`build_opencode_telemetry_writer` is never called from `create_app`/
`__main__.py`; a later issue's run-submission route/executor loop is what
actually constructs one and drives its methods.

A real gap this module closes as a side effect: `ansina.opencode.events.
parse_run_event` redacts the *output* event stream (`RunEvent.payload`/
`raw_type`) but nothing anywhere redacts `RunRequest.prompt` — arbitrary user
input that could carry a pasted secret. `record_submitted` below is the first
code path that ever puts a prompt through `ansina.logging.redaction.redact`.

**No `ansina.heart` import anywhere in this module's own dependency chain**
(`ansina.telemetry.rotation`, `ansina.opencode.events`, `ansina.opencode
.interventions`, `ansina.logging.redaction`, stdlib only) — unlike
`ansina.telemetry.sampler`, which needs `ansina.heart.tick.loop.TickController` at
runtime and is therefore deliberately kept out of `ansina.telemetry.__init__`'s
own re-exports (see that package's module docstring), this module carries no such
risk and is eagerly re-exported from `ansina.opencode.__init__` with no cycle.
`record_intervention` (issue #79) takes its `outcome` as a plain `str` rather than
`ansina.heart.journal.OpencodeInterventionStatus` specifically to preserve this —
the caller (`ansina.opencode.service.OpencodeRunService`, or
`heart.tick.opencode_intervention_handler.OpencodeInterventionHandler` for the one
action the service doesn't dispatch) always holds that enum's own `.value` string
already, the same "plain string, not the enum" shape
`_TERMINAL_STATUS_BY_RUN_STATUS`/`_TERMINAL_STATUSES` elsewhere in this package
already use for `opencode_runs.status`'s own `CHECK`-constrained values.

**`record_intervention` — the first real emitter of the reserved `"intervention"`
event (issue #79)**: one line per attempted `OpencodeAction`, written through the
same `_write` path as every other method here. `run_id` is `str | None` since
`OpencodeAction.PAUSE_INTAKE` has no single triggering run — `_next_seq`'s own
`terminal` branch is only ever consulted when `run_id` is not `None` (an
intervention event is never itself terminal for a run's own `seq` sequence, so
this never pops a real run's counter either way); a `None` run id always writes
`seq=0` with no map entry at all.

**No `ansina.storage`/`Database` dependency at all** — the mutable run row (a
later issue's own concern) is a separate thing from this append-only trace;
this writer never opens a database connection and never needs one.

`self._seq_by_run` tracks one monotonic counter per in-flight `run_id`,
incremented on every line written for that run and popped the moment a
terminal event (`record_outcome`/`record_cancelled`) is written — so the map
never grows unbounded across the daemon's whole lifetime, no matter how many
runs it has driven. A consumer of the resulting corpus can detect a dropped
line for a given `run_id` by checking for a gap in its own `seq` values (see
`docs/ml/corpus-contract.md`'s own gap-detection note for this family).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from typing import Any

from ansina.config.settings import Settings
from ansina.logging import get_logger
from ansina.logging.redaction import redact
from ansina.opencode.events import RunEvent, RunOutcome, RunRequest
from ansina.opencode.interventions import OpencodeAction
from ansina.telemetry.rotation import SpooledRotatingWriter

logger = get_logger(__name__)

Clock = Callable[[], float]

# The file-prefix family this writer's own `SpooledRotatingWriter` owns — a
# module constant, not a setting (the issue's own "Config keys added: None"
# line), mirroring `"samples"`/`"log"` in `ansina.telemetry.sampler`/
# `ansina.telemetry.log_mirror`.
_FILE_PREFIX = "opencode"

# A forward-compatible, best-effort passthrough: if a `RunEvent.payload`
# happens to parse as a JSON object carrying any of these keys, they're
# promoted to top-level fields on the written line (exactly the AC's own named
# examples — a tool call's `tool`/`command`/`path`, a permission denial's
# `permission`/`pattern`/`decision`, a usage report's `prompt_tokens`/
# `completion_tokens`/`cost`). This is deliberately *not* a classification
# decision keyed off `RunEvent.type` (the `ansina.opencode.events` table is
# the one place that classifies; the line carries `raw_type`, not `type`) —
# just a flat, no-policy field passthrough. `payload` itself is always kept
# too, so nothing is ever lost because a key wasn't on this list yet.
_KNOWN_EVENT_FIELDS: tuple[str, ...] = (
    "tool",
    "command",
    "path",
    "permission",
    "pattern",
    "decision",
    "prompt_tokens",
    "completion_tokens",
    "cost",
)

# A terminal event pops the run's own seq counter — see module docstring.
_TERMINAL_EVENTS = frozenset({"completed", "failed", "timeout", "cancelled"})

# How much of `RunRequest.prompt` to preview in a `submitted` line, as a
# fraction of the writer's own `max_line_bytes` cap — generous enough to be
# useful, small enough that `_write`'s own cap re-assertion is a rare
# fallback rather than the normal path for every submitted run.
_PROMPT_PREVIEW_FRACTION = 4


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncates `text` to at most `max_bytes` UTF-8 bytes, dropping a
    trailing multi-byte character split at the boundary rather than raising
    (`errors="ignore"`) — the identical helper `ansina.opencode.events.
    parse_run_event` already uses for the same reason, duplicated locally
    (both modules are small and runtime, not a dev-tooling/runtime split
    worth threading a shared import through) rather than importing a
    module-private name across files.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _redact_values(value: object) -> object:
    """`value` with `redact()` applied to every string in it, *before* it is
    serialized. Redacting the serialized line instead lets a pattern's value span
    (`token=<value>`) swallow the backslash that escapes the next quote, leaving a
    line that is no longer valid JSON.
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: _redact_values(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_values(item) for item in value]
    return value


def _extract_known_fields(payload: str) -> dict[str, Any]:
    """Best-effort: if `payload` parses as a JSON object, returns whichever of
    `_KNOWN_EVENT_FIELDS` it carries. Returns `{}` on anything else (not valid
    JSON — `parse_run_event`'s own truncation can cut a line mid-object — or
    not an object at all) rather than raising; this is a convenience
    flattening for a query engine, never a required classification.
    """
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {key: parsed[key] for key in _KNOWN_EVENT_FIELDS if key in parsed}


class OpencodeTelemetryWriter:
    """Pure sink: every `record_*` method below builds one JSON line and
    appends it via `SpooledRotatingWriter.write_line`, inside its own
    swallow-and-log boundary — a write never raises into the caller, the same
    "fault isolation at the boundary" contract `SpooledRotatingWriter.
    _enforce_budget`'s own docstring already names, applied here the way
    `ansina.telemetry.log_mirror.TelemetryLogHandler.emit`/`ansina.telemetry.
    sampler.TelemetrySampler._run` each apply it at their own call site.

    Flat methods, not a per-run handle object: `run_id`/`session_id` are
    passed to every call rather than captured by a returned object, keeping
    this class's own surface a single, simple "pure sink" shape. A future
    caller that wants an `ansina.opencode.runner.OnEvent`-compatible callback
    binds `run_id`/`session_id` itself via `functools.partial(writer.
    record_event, run_id, session_id)`.
    """

    def __init__(
        self,
        *,
        writer: SpooledRotatingWriter,
        max_line_bytes: int,
        clock: Clock = time.time,
    ) -> None:
        self._writer = writer
        self._max_line_bytes = max_line_bytes
        self._clock = clock
        self._seq_by_run: dict[str, int] = {}

    def record_submitted(
        self,
        run_id: str,
        session_id: str | None,
        request: RunRequest,
        *,
        origin: str,
    ) -> None:
        """`event: "submitted"` — the first line for a run, before any
        subprocess exists. `origin` is the plain-string value of
        `ansina.opencode.repository.OpencodeRunOrigin` (`manual`/`intervention`/
        `agenda`), who started the run — a string, like `record_intervention`'s
        `outcome`, so this module imports nothing it does not need. `session_id`
        is the *requested* session: `None` when the run will create one, the parent
        when `request.fork` is set. `request.prompt` is previewed (truncated here,
        redacted uniformly by `_write` below) since it is arbitrary,
        unbounded user input that has never passed through `ansina.logging.
        redaction.redact` anywhere else in this codebase.
        """
        preview = _truncate_utf8(
            request.prompt, self._max_line_bytes // _PROMPT_PREVIEW_FRACTION
        )
        self._write(
            run_id,
            session_id,
            "submitted",
            {
                "prompt": preview,
                "continue_last": request.continue_last,
                "fork": request.fork,
                "model": request.model,
                "agent": request.agent,
                "auto_approve": request.auto_approve,
                "origin": origin,
            },
        )

    def record_started(self, run_id: str, session_id: str | None) -> None:
        """`event: "started"` — the subprocess has actually been spawned (or
        its spawn attempted, per `ansina.opencode.runner`'s own admission-
        control framing). No fields.
        """
        self._write(run_id, session_id, "started", {})

    def record_event(
        self, run_id: str, session_id: str | None, event: RunEvent
    ) -> None:
        """`event: "run_event"` — one line per classified line from the run's
        own stdout stream. Signature-compatible with `ansina.opencode.
        runner.OnEvent` (`Callable[[RunEvent], None]`) once `run_id`/
        `session_id` are bound by the caller — see class docstring.
        """
        fields: dict[str, Any] = {
            "raw_type": event.raw_type,
            "payload": event.payload,
        }
        fields.update(_extract_known_fields(event.payload))
        self._write(run_id, session_id, "run_event", fields)

    def record_outcome(
        self, run_id: str, session_id: str | None, outcome: RunOutcome
    ) -> None:
        """`event: outcome.status.value` — one of `"completed"`/`"failed"`/
        `"timeout"`, directly off `RunStatus`. Terminal: pops the run's own
        seq counter (see module docstring).
        """
        self._write(
            run_id,
            session_id,
            outcome.status.value,
            {
                "exit_code": outcome.exit_code,
                "duration_seconds": outcome.duration_seconds,
                "events_emitted": outcome.events_emitted,
                "events_skipped": outcome.events_skipped,
                "truncated": outcome.truncated,
                "error": outcome.error,
            },
        )

    def record_cancelled(
        self, run_id: str, session_id: str | None, *, duration_seconds: float
    ) -> None:
        """`event: "cancelled"` — the one outcome `RunOutcome` cannot itself
        represent: `ansina.opencode.http_runner.OpencodeHttpRunner.run()` lets
        `asyncio.CancelledError` propagate rather than resolving it into a
        `RunOutcome` (see that module's own docstring), so a future caller
        that catches the cancellation reports it here explicitly. Terminal.
        """
        self._write(
            run_id, session_id, "cancelled", {"duration_seconds": duration_seconds}
        )

    def record_intervention(
        self,
        run_id: str | None,
        session_id: str | None,
        action: OpencodeAction,
        outcome: str,
        *,
        detail: str,
    ) -> None:
        """`event: "intervention"` — the first real emitter of this family's
        reserved event (issue #79). `run_id` is `None` for `OpencodeAction
        .PAUSE_INTAKE`, which has no single triggering run; every other action
        carries the run id it was attempted against. Never terminal — an
        intervention is a side event on an otherwise still-active (or already-
        terminal, for `RETRY`/`NUDGE` against a run that just failed) run, never
        itself the thing that pops that run's own `seq` counter.

        `outcome` is a plain `str` — one of `"applied"`/`"declined"`/
        `"unsupported"`/`"error"`, the exact values of `ansina.heart.journal
        .OpencodeInterventionStatus` — rather than that enum, so this module stays
        free of any `ansina.heart` import (see module docstring).
        """
        self._write(
            run_id,
            session_id,
            "intervention",
            {"action": action.value, "outcome": outcome, "detail": detail},
        )

    def record_day_close(
        self,
        session_id: str,
        *,
        day: str,
        outcome: str,
        detail: str,
        handoff_run_id: str | None,
        compact_seconds: float | None,
    ) -> None:
        """`event: "day_close"` — how the end-of-day step ended one day's session
        (issue #101, `ansina.opencode.end_of_day.DayCloser`): `outcome` is
        `"compacted"` or `"closed"` (the `opencode_sessions.status` it ended in),
        `detail` the code-generated failure reason (empty when compacted).
        `run_id` is `None`: the day close belongs to no single run, so the handoff
        run it submitted is named by `handoff_run_id` (`None` when that submit was
        refused) and `compact_seconds` is how long the compaction took (`None` when
        it was never attempted). Never terminal, `seq` is `0` — the same shape as an
        intervention with no run.
        """
        self._write(
            None,
            session_id,
            "day_close",
            {
                "day": day,
                "outcome": outcome,
                "detail": detail,
                "handoff_run_id": handoff_run_id,
                "compact_seconds": compact_seconds,
            },
        )

    def _next_seq(self, run_id: str | None, *, terminal: bool) -> int:
        if run_id is None:
            return 0
        seq = self._seq_by_run.get(run_id, 0)
        if terminal:
            self._seq_by_run.pop(run_id, None)
        else:
            self._seq_by_run[run_id] = seq + 1
        return seq

    def _write(
        self,
        run_id: str | None,
        session_id: str | None,
        event: str,
        fields: Mapping[str, Any],
    ) -> None:
        try:
            seq = self._next_seq(run_id, terminal=event in _TERMINAL_EVENTS)
            line: dict[str, Any] = {
                "t": self._clock(),
                "run_id": run_id,
                "session_id": session_id,
                "seq": seq,
                "event": event,
                **fields,
            }
            serialized = json.dumps(
                _redact_values(line), separators=(",", ":"), default=str
            )
            if len(serialized.encode("utf-8")) > self._max_line_bytes:
                serialized = json.dumps(
                    {
                        "t": line["t"],
                        "run_id": run_id,
                        "session_id": session_id,
                        "seq": seq,
                        "event": event,
                        "truncated": True,
                    },
                    separators=(",", ":"),
                )
            self._writer.write_line(serialized)
        except Exception:
            logger.exception(
                "opencode telemetry: failed to write line",
                extra={"run_id": run_id, "event": event},
            )


def build_opencode_telemetry_writer(
    settings: Settings,
) -> OpencodeTelemetryWriter | None:
    """The `None`-when-off factory, mirroring `ansina.opencode.preflight.
    build_opencode_service`'s own gate: `None` when `[opencode] enabled` is
    `false`, not merely when the generic `[telemetry] enabled` is — this
    writer exists specifically to telemetry OpenCode runs, so gating on the
    narrower flag is correct (and `Settings._refuse_unobserved_executor`
    already guarantees `opencode.enabled=True` implies `telemetry.enabled=
    True`, so this is never looser in practice than gating on the generic
    flag would be).

    Budget (`spool_dir`/`max_file_bytes`/`max_spool_bytes`/`retention_hours`)
    comes from `[telemetry]`, the same shared pool `ansina.telemetry.sampler.
    build_telemetry_sampler` draws from for its own family; `max_line_bytes`
    reuses `[opencode] max_event_bytes` — no new config key for either, per
    the issue's own "Config keys added: None" line.

    **Not called from `create_app`/`__main__.py`** — see module docstring.
    """
    if not settings.opencode.enabled:
        return None
    telemetry = settings.telemetry
    writer = SpooledRotatingWriter(
        spool_dir=telemetry.spool_dir,
        file_prefix=_FILE_PREFIX,
        max_file_bytes=telemetry.max_file_bytes,
        max_spool_bytes=telemetry.max_spool_bytes,
        retention_hours=telemetry.retention_hours,
    )
    return OpencodeTelemetryWriter(
        writer=writer, max_line_bytes=settings.opencode.max_event_bytes
    )
