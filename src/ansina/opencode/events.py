"""The `AgentRunner.run()` data model: `RunRequest` in, a stream of `RunEvent`s
plus a terminal `RunOutcome` out. See issue #75.

Deliberately a thin, forward-compatible envelope rather than a typed mirror of
OpenCode's whole event vocabulary (the opencode.ai docs describe `--format json`
only as "raw JSON events, line-delimited"). `parse_run_event` extracts whatever
string the parsed JSON object carries under a `type` key (falling back to `event`)
into `RunEvent.raw_type`, maps it through `_RAW_TYPE_TO_EVENT_TYPE`, and defaults
anything unmapped to `RunEventType.OTHER`. `raw_type` is always preserved verbatim
(truncated+redacted, like `payload`), so classification only ever makes a
previously-`OTHER` event more specific.

Issue #90 populated the table from real v2.1.4 captures (committed under
`tests/unit/opencode/fixtures/`): the CLI path's line-delimited JSON
(`cli_tool_use.jsonl`, `cli_permission_denied.jsonl`) and the supervised server's
SSE stream (`sse_*.txt`). **One table, keyed by raw type string, serves both
runners**, so counts, Heart signals and telemetry see one vocabulary. Only
members the captures justify exist. The two paths differ in shape: the CLI emits a
single `tool_use` line per finished call, the server a `session.tool.called` then a
`session.tool.success|failed`, so `TOOL_CALL` is "a tool call happened" in both
(one per call) and `TOOL_RESULT` exists only on the SSE path.

A permission denial is not its own raw type on either path: the CLI reports a
`tool_use` whose `part.state.status` is `"error"` with `part.state.error` starting
`"Permission denied"`, and the server a `session.tool.failed` whose
`data.error.type` is `"permission.rejected"`. `parse_run_event` refines the
table's result into `PERMISSION_DENIED` from those two real shapes, so a denied
call counts as a denial (and `tally` still counts the CLI's denied call as a call).

Issue #103 adds `RunEvent.tool` (`ToolFacts`): the call id, tool name, a *hash* of the
arguments and whether the call failed, read from the same untruncated parse. It exists
for `ansina.opencode.progress.RunProgress` and is never persisted or sent to
telemetry.

Mirrors `heart.tick.decision`'s own shape exactly — one module holding both
the enum and the pure, `None`-returning parser (the issue's own "Reuses"
section names that module explicitly): `parse_run_event` never logs, never
raises, and never defaults a class the way `heart.tick.decision.
parse_decision` does, because this module does not own the "how do we handle
a line that doesn't parse" policy — `ansina.opencode.http_runner.OpencodeHttpRunner`
does, counting a `None` result as skipped rather than fatal.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from ansina.logging.redaction import redact


class RunEventType(StrEnum):
    """The normalized classification every `RunEvent` carries. `OTHER` is the
    mandatory forward-compat fallback (issue #75's own acceptance criterion:
    "An unrecognized event type normalizes to `other` and is still counted").
    Every other member is justified by a real capture (see module docstring).
    """

    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    PERMISSION_DENIED = "permission_denied"
    ERROR = "error"
    TEXT = "text"
    OTHER = "other"


_SSE_DENIAL_ERROR_TYPE = "permission.rejected"
_CLI_DENIAL_PREFIX = "Permission denied"
_CLI_TOOL_RAW_TYPE = "tool_use"
_SSE_TOOL_NAMED = "session.tool.input.started"
_SSE_TOOL_CALLED = "session.tool.called"
_SSE_TOOL_FAILED = "session.tool.failed"
_SSE_TOOL_RAW_TYPES = frozenset(
    {_SSE_TOOL_NAMED, _SSE_TOOL_CALLED, "session.tool.success", _SSE_TOOL_FAILED}
)

# Raw `type`/`event` string -> `RunEventType`: the one place classification is
# decided, shared by the CLI's JSON lines and the server's SSE events. `tool_use`
# is the CLI's single per-call line; `session.tool.called` is the server's.
_RAW_TYPE_TO_EVENT_TYPE: Mapping[str, RunEventType] = {
    _CLI_TOOL_RAW_TYPE: RunEventType.TOOL_CALL,
    _SSE_TOOL_CALLED: RunEventType.TOOL_CALL,
    "session.tool.success": RunEventType.TOOL_RESULT,
    _SSE_TOOL_FAILED: RunEventType.TOOL_RESULT,
    "session.execution.failed": RunEventType.ERROR,
    "text": RunEventType.TEXT,
    "session.text.ended": RunEventType.TEXT,
}


@dataclass(frozen=True, slots=True)
class ToolFacts:
    """What a tool event says about the call, read from the untruncated parse so a long
    payload never loses it. Transient: it feeds `ansina.opencode.progress.RunProgress`
    and is never persisted or written to telemetry, which is why the arguments appear
    only as a hash (enough to tell "the same call again" without keeping them).

    The server splits one call across events: `session.tool.input.started` carries the
    `name`, `session.tool.called` the `args_hash`, and `session.tool.success|failed`
    only the `call_id`. The CLI's single `tool_use` line carries all of them. A field a
    given event does not carry is `None`.
    """

    call_id: str | None = None
    name: str | None = None
    args_hash: str | None = None
    failed: bool = False


@dataclass(frozen=True, slots=True)
class RunEvent:
    """One classified, size-capped, redacted line from the run's event
    stream. `sequence` is the 0-based ordinal within this run, for ordering a
    downstream consumer (a future telemetry sink) can rely on without
    depending on arrival-order side channels.
    """

    type: RunEventType
    raw_type: str
    payload: str
    sequence: int
    session_id: str | None = None
    tool: ToolFacts | None = None


class RunStatus(StrEnum):
    """How a run concluded. `TIMEOUT` is deliberately distinct from `FAILED`
    (issue #75's own acceptance criterion) — a run that exceeded `[opencode]
    run_timeout_seconds` is a different condition than one whose child
    process exited non-zero or never spawned at all.
    """

    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class RunOutcome:
    """The terminal result `AgentRunner.run()` returns once the event stream
    ends — whether it ended because the child exited, because it was killed
    after `run_timeout_seconds`, or because `[opencode] max_run_output_bytes`
    was reached. `error` is a human-readable summary, set whenever `status`
    is not `COMPLETED`; `None` on a clean completion.
    """

    status: RunStatus
    exit_code: int | None
    events_emitted: int
    events_skipped: int
    duration_seconds: float
    truncated: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class CompactOutcome:
    """The terminal result of `AgentRunner.compact()` — never an exception. `error`
    is a human-readable reason, set whenever `compacted` is `False`.
    """

    compacted: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RunRequest:
    """Everything one `AgentRunner.run()` call needs. `model`/`agent`/
    `auto_approve` are per-call overrides of `[opencode] model`/`agent`/
    `auto_approve` — `None` (the default for each) means "use the configured
    value," not "omit the flag"; `ansina.opencode.http_runner.OpencodeHttpRunner` is
    what resolves that fallback, not this dataclass.

    `session_id`/`continue_last`/`fork` mirror `opencode run`'s own
    `--session`/`--continue`/`--fork` flags one-for-one. The workspace
    directory is never part of a request — it is always `[opencode]
    workspace_dir`, resolved by the runner from `Settings`, never
    per-request-overridable (the whole point of the confinement issue #74
    built).
    """

    prompt: str
    session_id: str | None = None
    continue_last: bool = False
    fork: bool = False
    model: str | None = None
    agent: str | None = None
    auto_approve: bool | None = None

    def __post_init__(self) -> None:
        if self.session_id is not None and self.continue_last:
            raise ValueError(
                "RunRequest: session_id and continue_last are mutually "
                "exclusive — pass at most one"
            )
        if self.fork and self.session_id is None and not self.continue_last:
            raise ValueError(
                "RunRequest: fork=True requires session_id or continue_last "
                "— forking only makes sense when continuing a session"
            )


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncates `text` to at most `max_bytes` UTF-8 bytes, dropping a
    trailing multi-byte character split at the boundary rather than raising
    (`errors="ignore"`) — a plain `text[:max_bytes]` character slice would
    both over- and under-count for any non-ASCII content, which a prompt's
    own output (file contents, non-English text) can routinely carry.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _as_dict(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def _is_permission_denial(parsed: Mapping[str, object]) -> bool:
    """True for the two real denial shapes: the server's `data.error.type ==
    "permission.rejected"` (a `session.tool.failed`) and the CLI's `part.state`
    with `status == "error"` and an `error` string starting `"Permission denied"`.
    """
    error = _as_dict(_as_dict(parsed.get("data")).get("error"))
    if error.get("type") == _SSE_DENIAL_ERROR_TYPE:
        return True
    state = _as_dict(_as_dict(parsed.get("part")).get("state"))
    message = state.get("error")
    return (
        state.get("status") == "error"
        and isinstance(message, str)
        and message.startswith(_CLI_DENIAL_PREFIX)
    )


_DENIABLE = frozenset({RunEventType.TOOL_CALL, RunEventType.TOOL_RESULT})


def _classify(raw_type: str, parsed: Mapping[str, object]) -> RunEventType:
    event_type = _RAW_TYPE_TO_EVENT_TYPE.get(raw_type, RunEventType.OTHER)
    if event_type in _DENIABLE and _is_permission_denial(parsed):
        return RunEventType.PERMISSION_DENIED
    return event_type


def tally(event: RunEvent) -> tuple[int, int]:
    """`(tool_calls, permission_denials)` this one event contributes to a run's
    `tool_call_count`/`permission_denied_count`: one tool call is counted once on
    both paths. The server's denial is a `session.tool.failed` that follows an
    already-counted `session.tool.called`, but the CLI's denied `tool_use` is the
    only line for that call, so it counts as both a call and a denial.
    """
    denied = event.type is RunEventType.PERMISSION_DENIED
    called = event.type is RunEventType.TOOL_CALL or (
        denied and event.raw_type == _CLI_TOOL_RAW_TYPE
    )
    return int(called), int(denied)


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _args_hash(arguments: object) -> str | None:
    """A short digest of a call's arguments, `None` when the event carried none. Key
    order and whitespace do not change it, so the same call hashes the same.
    """
    if arguments is None:
        return None
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _tool_facts(raw_type: str, parsed: Mapping[str, object]) -> ToolFacts | None:
    """The `ToolFacts` of a tool event on either path, `None` for anything else."""
    if raw_type == _CLI_TOOL_RAW_TYPE:
        part = _as_dict(parsed.get("part"))
        state = _as_dict(part.get("state"))
        return ToolFacts(
            call_id=_non_empty_str(part.get("id")),
            name=_non_empty_str(part.get("tool")),
            args_hash=_args_hash(state.get("input")),
            failed=state.get("status") == "error",
        )
    if raw_type not in _SSE_TOOL_RAW_TYPES:
        return None
    data = _as_dict(parsed.get("data"))
    return ToolFacts(
        call_id=_non_empty_str(data.get("id")),
        name=_non_empty_str(data.get("name")),
        args_hash=_args_hash(data.get("input")),
        failed=raw_type == _SSE_TOOL_FAILED,
    )


def _session_id_of(parsed: dict[str, object]) -> str | None:
    """The OpenCode session a server event belongs to: `data.sessionID`, the field
    `OpencodeHttpRunner` itself filters on (pinned by `sse_*.txt`). Read from the
    untruncated parse, so a long payload never loses it. Anything that is not a
    non-empty string, and any line without a `data` object, is `None`.
    """
    data = parsed.get("data")
    candidate = data.get("sessionID") if isinstance(data, dict) else None
    return candidate if isinstance(candidate, str) and candidate else None


def parse_run_event(
    line: str, *, max_event_bytes: int, sequence: int
) -> RunEvent | None:
    """One line of `opencode run --format json`'s stdout -> a `RunEvent`, or
    `None` if the line is blank or not a JSON object — the `try_parse_decision`
    seam (`heart.tick.decision`): pure, no logging, no default, leaving the
    "what does an unparseable line mean" policy entirely to the caller.

    Classification happens against the **original, untruncated** text — the
    only thing truncated+redacted is what ends up on `RunEvent.payload`/
    `raw_type`, matching issue #75's own acceptance criterion ("every captured
    event payload is truncated ... and run through redact() ... before it
    leaves the adapter"): truncating before parsing could cut a line
    mid-object and make every single line look malformed.
    """
    stripped = line.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None

    raw_type = parsed.get("type")
    if not isinstance(raw_type, str):
        raw_type = parsed.get("event")
    if not isinstance(raw_type, str):
        raw_type = ""

    event_type = _classify(raw_type, parsed)
    payload = redact(_truncate_utf8(stripped, max_event_bytes))
    redacted_raw_type = redact(_truncate_utf8(raw_type, max_event_bytes))
    return RunEvent(
        type=event_type,
        raw_type=redacted_raw_type,
        payload=payload,
        sequence=sequence,
        session_id=_session_id_of(parsed),
        tool=_tool_facts(raw_type, parsed),
    )
