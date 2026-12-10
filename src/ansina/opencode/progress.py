"""`RunProgress` — one running run's in-memory progress state, for the Heart's
supervision signals. See issue #103.

The same shape as `OpencodeRunService._last_event_at` (issue #78): kept only in memory,
one instance per `running` run, created when the run starts and dropped when its task
ends, so it never grows without bound and nothing here reaches `opencode_runs` or
telemetry. A tool call's *arguments* are only ever seen as the digest
`ansina.opencode.events.ToolFacts.args_hash`, never stored.

It tracks four things from the run's tool events, on both the server's SSE stream and
the CLI's `tool_use` lines (one vocabulary, `ansina.opencode.events`):

- the **identical-call streak**: how many times in a row the same tool was called with
  the same arguments (a different call resets it to one);
- **tool failures**: when each tool failed, bounded per tool, so a reader can count the
  failures inside whatever window it cares about (a denial is a failure here);
- the **tool call count** so far (live, in memory: how large the run is);
- the **edit/write call count**, the one number persisted (as
  `opencode_runs.edit_call_count`) so a finished run can be judged "produced no diff".

The server reports the tool's name only on `session.tool.input.started`, and the later
`called`/`success`/`failed` events carry just the call id, so the name is remembered
by call id until that call resolves. A call whose name is unknown is not tracked: it
could not be attributed to a tool.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping

from ansina.opencode.events import RunEvent, RunEventType, tally

# The tools that change files. `edit` and `write` are the names OpenCode's permission
# model gates (`docs/opencode.md`); a run that never calls either produced no diff.
EDIT_TOOLS: frozenset[str] = frozenset({"edit", "write"})

# Failure timestamps kept per tool. Plenty for any sensible "N within a window"
# threshold, and the cap is what keeps a failing loop from growing this unbounded.
_MAX_FAILURES_PER_TOOL = 32


class RunProgress:
    """Folds one run's events into its progress state. Not thread-safe by design: only
    the run's own `on_event` callback writes it, on the event loop.
    """

    def __init__(self) -> None:
        self._names: dict[str, str] = {}
        self._streak_key: tuple[str, str | None] | None = None
        self._streak = 0
        self._failures: dict[str, deque[str]] = {}
        self._edit_calls = 0
        self._tool_calls = 0

    @property
    def identical_call_streak(self) -> int:
        """How many times in a row the latest call repeated (`0` before any call)."""
        return self._streak

    @property
    def identical_call_tool(self) -> str | None:
        """The tool the current streak is on, `None` before any call."""
        return self._streak_key[0] if self._streak_key is not None else None

    @property
    def tool_failure_times(self) -> Mapping[str, tuple[str, ...]]:
        """Per tool, the ISO timestamps of its recent failures, oldest first. A copy."""
        return {tool: tuple(times) for tool, times in self._failures.items()}

    @property
    def tool_calls(self) -> int:
        """Tool calls made so far in this run."""
        return self._tool_calls

    @property
    def edit_calls(self) -> int:
        return self._edit_calls

    def observe(self, event: RunEvent, *, at: str) -> None:
        """Folds one event in; `at` is the ISO timestamp the run service stamped it."""
        facts = event.tool
        if facts is None:
            return
        called = bool(tally(event)[0])
        if facts.call_id is not None and facts.name is not None and not called:
            self._names[facts.call_id] = facts.name
        name = facts.name
        if name is None and facts.call_id is not None:
            name = self._names.get(facts.call_id)
        if name is not None:
            if called:
                self._record_call(name, facts.args_hash)
            if facts.failed:
                self._record_failure(name, at)
        if facts.call_id is not None and (
            facts.failed or event.type is RunEventType.TOOL_RESULT
        ):
            self._names.pop(facts.call_id, None)

    def _record_call(self, name: str, args_hash: str | None) -> None:
        key = (name, args_hash)
        self._streak = self._streak + 1 if key == self._streak_key else 1
        self._streak_key = key
        self._tool_calls += 1
        if name in EDIT_TOOLS:
            self._edit_calls += 1

    def _record_failure(self, name: str, at: str) -> None:
        times = self._failures.setdefault(name, deque(maxlen=_MAX_FAILURES_PER_TOOL))
        times.append(at)
