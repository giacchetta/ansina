from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ansina.auth.clock import iso, utc_now
from ansina.heart.tick.prompts import DEFAULT_TEMPLATE, NO_PENDING_STATE
from ansina.heart.tick.snapshot import (
    SnapshotItem,
    build_prompt,
    collect_items,
)
from ansina.heart.tick.sources.opencode_state import (
    OpencodeStateSource,
    ProgressThresholds,
    failing_tool,
    over_budget_seconds,
    stuck_loop,
)


@dataclass(frozen=True, slots=True)
class _FakeRunningRun:
    id: str
    started_at: str | None
    last_event_at: str | None
    identical_call_streak: int = 0
    identical_call_tool: str | None = None
    tool_failure_times: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    tool_call_count: int = 0


@dataclass(frozen=True, slots=True)
class _FakeOutcomeCounts:
    failed: int = 0
    timeout: int = 0
    permission_denied: int = 0
    no_diff: int = 0


class _FakeProbe:
    def __init__(
        self,
        *,
        intake_paused: bool = False,
        counts: Mapping[str, int] | None = None,
        running: Sequence[_FakeRunningRun] = (),
        outcomes: _FakeOutcomeCounts | None = None,
    ) -> None:
        self.intake_paused = intake_paused
        self._counts = dict(counts or {})
        self._running = list(running)
        self._outcomes = outcomes if outcomes is not None else _FakeOutcomeCounts()
        self.recent_outcome_calls: list[str] = []
        self.running_calls = 0

    def counts_by_status(self) -> Mapping[str, int]:
        return dict(self._counts)

    def running_runs(self) -> Sequence[_FakeRunningRun]:
        self.running_calls += 1
        return list(self._running)

    def recent_outcome_counts(self, *, since: str) -> _FakeOutcomeCounts:
        self.recent_outcome_calls.append(since)
        return self._outcomes


_NOW = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)


def _source(
    probe: _FakeProbe,
    *,
    now: datetime | None = _NOW,
    stall_seconds: float = 300,
    recent_window_minutes: int = 15,
    stuck_loop_repeats: int = 5,
    tool_failure_repeats: int = 3,
    tool_failure_window_seconds: float = 120,
    run_soft_limit_seconds: float = 600,
) -> OpencodeStateSource:
    return OpencodeStateSource(
        probe,
        stall_seconds=stall_seconds,
        recent_window_minutes=recent_window_minutes,
        stuck_loop_repeats=stuck_loop_repeats,
        tool_failure_repeats=tool_failure_repeats,
        tool_failure_window_seconds=tool_failure_window_seconds,
        run_soft_limit_seconds=run_soft_limit_seconds,
        clock=_clock(now) if now is not None else utc_now,
    )


def _clock(value: datetime) -> Callable[[], datetime]:
    return lambda: value


# --- shape: always exactly four items, named "opencode_state" ----------------------


def test_collect_returns_exactly_four_items_named_opencode_state() -> None:
    source = _source(_FakeProbe(), stall_seconds=300, recent_window_minutes=15)

    items = source.collect()

    assert len(items) == 4
    assert all(item.source == "opencode_state" for item in items)
    assert source.name == "opencode_state"


# --- activity item --------------------------------------------------------------


def test_activity_item_reports_counts_and_accepting_intake() -> None:
    source = _source(
        _FakeProbe(counts={"queued": 2, "running": 1}, intake_paused=False),
        stall_seconds=300,
        recent_window_minutes=15,
    )

    item = source.collect()[0]

    assert item.text == "OpenCode: 2 queued, 1 running. Intake accepting new runs."
    assert item.priority == 5


def test_activity_item_reports_paused_intake() -> None:
    source = _source(
        _FakeProbe(intake_paused=True), stall_seconds=300, recent_window_minutes=15
    )

    item = source.collect()[0]

    assert item.text == "OpenCode: 0 queued, 0 running. Intake paused."


def test_activity_item_defaults_missing_statuses_to_zero() -> None:
    """`counts_by_status()` omits a status with zero current rows rather than
    reporting an explicit `0` — this source must still render `0` for it."""
    source = _source(_FakeProbe(counts={}), stall_seconds=300, recent_window_minutes=15)

    item = source.collect()[0]

    assert "0 queued, 0 running" in item.text


# --- stalled-run detection --------------------------------------------------------


def test_stalled_item_reports_no_stalled_runs_when_none_are_running() -> None:
    source = _source(
        _FakeProbe(running=()), stall_seconds=300, recent_window_minutes=15
    )

    item = source.collect()[1]

    assert item.text == "No stalled OpenCode runs."
    assert item.priority == 5


def test_stalled_item_flags_a_run_with_no_recent_event_past_the_threshold() -> None:
    """A run started long ago with no event at all — `started_at` is the staleness
    reference when `last_event_at` is `None`.
    """
    old_start = iso(_NOW - timedelta(seconds=400))
    source = _source(
        _FakeProbe(running=[_FakeRunningRun("run-1", old_start, None)]),
        stall_seconds=300,
        recent_window_minutes=15,
    )

    item = source.collect()[1]

    assert "1 OpenCode run(s) stalled" in item.text
    assert "run-1" in item.text
    assert item.priority == 50


def test_stalled_item_distinguishes_long_but_healthy_from_stalled() -> None:
    """The AC's own required distinction: a run with an old `started_at` but a
    *recent* `last_event_at` is still actively producing events and must not be
    reported as stalled — only a run whose most recent signal (of either kind) is
    older than `stall_seconds` counts.
    """
    very_old_start = iso(_NOW - timedelta(hours=5))
    recent_event = iso(_NOW - timedelta(seconds=10))
    old_event = iso(_NOW - timedelta(seconds=400))
    source = _source(
        _FakeProbe(
            running=[
                _FakeRunningRun("healthy-long-runner", very_old_start, recent_event),
                _FakeRunningRun("truly-stalled", very_old_start, old_event),
            ]
        ),
        stall_seconds=300,
        recent_window_minutes=15,
    )

    item = source.collect()[1]

    assert "healthy-long-runner" not in item.text
    assert "truly-stalled" in item.text
    assert "1 OpenCode run(s) stalled" in item.text


def test_stalled_item_skips_a_run_with_neither_last_event_nor_started_at() -> None:
    """Defensive: can't happen through any designed path, but must not crash the
    whole snapshot collection either.
    """
    source = _source(
        _FakeProbe(running=[_FakeRunningRun("malformed", None, None)]),
        stall_seconds=300,
        recent_window_minutes=15,
    )

    item = source.collect()[1]

    assert item.text == "No stalled OpenCode runs."


def test_stalled_item_reports_multiple_stalled_runs() -> None:
    old_event = iso(_NOW - timedelta(seconds=301))
    source = _source(
        _FakeProbe(
            running=[
                _FakeRunningRun("a", None, old_event),
                _FakeRunningRun("b", None, old_event),
            ]
        ),
        stall_seconds=300,
        recent_window_minutes=15,
    )

    item = source.collect()[1]

    assert "2 OpenCode run(s) stalled" in item.text
    assert "a" in item.text and "b" in item.text


# --- issue #103: progress signals ---------------------------------------------------

_HEALTHY = "OpenCode runs are making progress."


def _progress_text(probe: _FakeProbe, **overrides: float) -> tuple[str, int]:
    item = _source(probe, **overrides).collect()[2]  # type: ignore[arg-type]
    return item.text, item.priority


def test_progress_item_is_a_single_quiet_line_when_nothing_is_running() -> None:
    assert _progress_text(_FakeProbe()) == (_HEALTHY, 5)


def test_a_healthy_running_run_trips_no_signal() -> None:
    run = _FakeRunningRun(
        "run-1",
        iso(_NOW - timedelta(seconds=60)),
        iso(_NOW - timedelta(seconds=5)),
        identical_call_streak=2,
        identical_call_tool="read",
        tool_failure_times={"read": (iso(_NOW - timedelta(seconds=10)),)},
    )

    assert _progress_text(_FakeProbe(running=[run])) == (_HEALTHY, 5)


def test_a_stuck_loop_trips_exactly_at_the_threshold() -> None:
    below = _FakeRunningRun(
        "a", None, None, identical_call_streak=4, identical_call_tool="read"
    )
    at = _FakeRunningRun(
        "b", None, None, identical_call_streak=5, identical_call_tool="grep"
    )

    assert _progress_text(_FakeProbe(running=[below])) == (_HEALTHY, 5)
    text, priority = _progress_text(_FakeProbe(running=[below, at]))
    assert text == (
        "1 OpenCode run(s) stuck repeating the same tool call "
        "(>= 5 identical calls in a row): b (grep)."
    )
    assert priority == 50


def test_a_tool_failing_repeatedly_inside_the_window_trips() -> None:
    recent = tuple(iso(_NOW - timedelta(seconds=s)) for s in (10, 30, 60))
    run = _FakeRunningRun("run-1", None, None, tool_failure_times={"shell": recent})

    text, priority = _progress_text(_FakeProbe(running=[run]))

    assert text == (
        "1 OpenCode run(s) with a tool failing repeatedly "
        "(>= 3 failures in 120s): run-1 (shell)."
    )
    assert priority == 50


def test_failures_older_than_the_window_do_not_count() -> None:
    mixed = (
        iso(_NOW - timedelta(seconds=500)),
        iso(_NOW - timedelta(seconds=400)),
        iso(_NOW - timedelta(seconds=10)),
    )
    run = _FakeRunningRun("run-1", None, None, tool_failure_times={"shell": mixed})

    assert _progress_text(_FakeProbe(running=[run])) == (_HEALTHY, 5)


def test_failures_of_different_tools_are_not_added_together() -> None:
    recent = (iso(_NOW - timedelta(seconds=10)), iso(_NOW - timedelta(seconds=20)))
    run = _FakeRunningRun(
        "run-1", None, None, tool_failure_times={"shell": recent, "read": recent}
    )

    assert _progress_text(_FakeProbe(running=[run])) == (_HEALTHY, 5)


def test_the_tool_with_the_most_recent_failures_is_the_one_named() -> None:
    two = tuple(iso(_NOW - timedelta(seconds=s)) for s in (10, 20, 30))
    four = tuple(iso(_NOW - timedelta(seconds=s)) for s in (10, 20, 30, 40))
    run = _FakeRunningRun(
        "run-1", None, None, tool_failure_times={"read": two, "shell": four}
    )

    text, _ = _progress_text(_FakeProbe(running=[run]))

    assert "run-1 (shell)" in text and "read" not in text


def test_equally_failing_tools_are_named_deterministically() -> None:
    three = tuple(iso(_NOW - timedelta(seconds=s)) for s in (10, 20, 30))
    run = _FakeRunningRun(
        "run-1", None, None, tool_failure_times={"read": three, "write": three}
    )

    text, _ = _progress_text(_FakeProbe(running=[run]))

    assert "run-1 (write)" in text


def test_a_run_past_the_soft_limit_is_over_budget() -> None:
    old = _FakeRunningRun("slow", iso(_NOW - timedelta(seconds=601)), None)
    fresh = _FakeRunningRun("fresh", iso(_NOW - timedelta(seconds=599)), None)

    text, priority = _progress_text(_FakeProbe(running=[old, fresh]))

    assert text == "1 OpenCode run(s) past the 600s soft time limit: slow."
    assert priority == 50


def test_a_run_with_no_started_at_is_never_over_budget() -> None:
    assert _progress_text(_FakeProbe(running=[_FakeRunningRun("odd", None, None)])) == (
        _HEALTHY,
        5,
    )


def test_the_soft_limit_is_configurable() -> None:
    run = _FakeRunningRun("r", iso(_NOW - timedelta(seconds=100)), None)

    text, _ = _progress_text(_FakeProbe(running=[run]), run_soft_limit_seconds=60)

    assert "past the 60s soft time limit: r." in text


def test_every_firing_signal_is_reported_in_the_one_item() -> None:
    recent = tuple(iso(_NOW - timedelta(seconds=s)) for s in (10, 20, 30))
    run = _FakeRunningRun(
        "run-1",
        iso(_NOW - timedelta(seconds=900)),
        iso(_NOW - timedelta(seconds=1)),
        identical_call_streak=7,
        identical_call_tool="read",
        tool_failure_times={"shell": recent},
    )

    text, priority = _progress_text(_FakeProbe(running=[run]))

    assert "stuck repeating" in text
    assert "failing repeatedly" in text
    assert "soft time limit" in text
    assert priority == 50


def test_thresholds_come_from_the_constructor() -> None:
    run = _FakeRunningRun(
        "r", None, None, identical_call_streak=3, identical_call_tool="read"
    )

    assert _progress_text(_FakeProbe(running=[run]))[0] == _HEALTHY
    text, _ = _progress_text(_FakeProbe(running=[run]), stuck_loop_repeats=3)
    assert "(>= 3 identical calls in a row): r (read)." in text


def test_the_running_runs_are_read_once_per_collect() -> None:
    probe = _FakeProbe(running=[_FakeRunningRun("r", None, None)])
    source = _source(probe)

    source.collect()

    assert probe.running_calls == 1


def test_a_healthy_progress_item_is_a_fixed_shape_and_never_mentions_a_transcript() -> (
    None
):
    """The item is code-generated from counts and tool names only: the arguments of
    a call never reach it."""
    run = _FakeRunningRun(
        "r", None, None, identical_call_streak=9, identical_call_tool="read"
    )

    text, _ = _progress_text(_FakeProbe(running=[run]))

    assert "path" not in text and "argument" not in text.replace("arguments", "")


# --- recent outcomes ---------------------------------------------------------------


def test_recent_outcomes_item_nominal_when_nothing_has_failed() -> None:
    source = _source(
        _FakeProbe(outcomes=_FakeOutcomeCounts()),
        stall_seconds=300,
        recent_window_minutes=15,
    )

    item = source.collect()[3]

    assert item.text == (
        "No OpenCode failures, timeouts, or permission denials in the last 15m."
    )
    assert item.priority == 5


def test_recent_outcomes_item_reports_nonzero_counts_at_fault_priority() -> None:
    source = _source(
        _FakeProbe(
            outcomes=_FakeOutcomeCounts(failed=2, timeout=1, permission_denied=3)
        ),
        stall_seconds=300,
        recent_window_minutes=15,
    )

    item = source.collect()[3]

    assert item.text == (
        "OpenCode, last 15m: 2 failed, 1 timed out, 3 permission denial(s)."
    )
    assert item.priority == 50


def test_recent_outcomes_item_reports_agenda_runs_that_produced_no_edits() -> None:
    source = _source(_FakeProbe(outcomes=_FakeOutcomeCounts(no_diff=2)))

    item = source.collect()[3]

    assert item.text == (
        "OpenCode, last 15m: 0 failed, 0 timed out, 0 permission denial(s), "
        "2 agenda run(s) finished with no edits."
    )
    assert item.priority == 50


def test_recent_outcomes_item_leaves_no_diff_out_when_there_is_none() -> None:
    source = _source(_FakeProbe(outcomes=_FakeOutcomeCounts(failed=1)))

    assert "no edits" not in source.collect()[3].text


def test_recent_outcomes_item_queries_since_the_configured_window() -> None:
    probe = _FakeProbe(outcomes=_FakeOutcomeCounts())
    source = _source(probe, stall_seconds=300, recent_window_minutes=20)

    source.collect()

    assert probe.recent_outcome_calls == [iso(_NOW - timedelta(minutes=20))]


# --- prompt-budget proof -----------------------------------------------------------


def test_worst_case_snapshot_fits_the_token_budget_after_trimming() -> None:
    """Worst case: `max_concurrent_runs`-many stalled runs, each with a long id, plus
    every failure/timeout/permission-denial count nonzero — `build_prompt` must still
    trim the result to fit `context_tokens - max_output_tokens`, the same proof
    `RecentJournalSource`'s own issue (#55) required for its source.
    """
    max_concurrent_runs = 10
    old_event = iso(_NOW - timedelta(seconds=9999))
    running = [
        _FakeRunningRun(f"run-{'x' * 32}-{i}", None, old_event)
        for i in range(max_concurrent_runs)
    ]
    probe = _FakeProbe(
        counts={"queued": 10, "running": max_concurrent_runs},
        running=running,
        outcomes=_FakeOutcomeCounts(failed=99, timeout=99, permission_denied=99),
        intake_paused=True,
    )
    source = _source(probe, stall_seconds=300, recent_window_minutes=15)

    budget_tokens = 8192 - 512  # the real `[heart]` default headroom
    prompt = build_prompt(
        list(source.collect()), budget_tokens=budget_tokens, token_count=len
    )

    assert prompt.tokens <= budget_tokens


def test_worst_case_snapshot_is_trimmed_rather_than_overflowing_a_tiny_budget() -> None:
    """The same worst-case snapshot as above, against a budget too small to hold it
    whole — `build_prompt` must still never exceed it, trimming lowest-priority
    items first (this source's own info items, then its fault items) rather than
    ever overflowing.
    """
    old_event = iso(_NOW - timedelta(seconds=9999))
    running = [
        _FakeRunningRun(f"run-{'x' * 32}-{i}", None, old_event) for i in range(10)
    ]
    probe = _FakeProbe(
        counts={"queued": 10, "running": 10},
        running=running,
        outcomes=_FakeOutcomeCounts(failed=99, timeout=99, permission_denied=99),
        intake_paused=True,
    )
    source = _source(probe, stall_seconds=300, recent_window_minutes=15)

    # The fixed template overhead `build_prompt` always pays, plus a little room —
    # not nearly enough to hold all three (long) items from the worst-case snapshot.
    empty_tokens = build_prompt([], budget_tokens=10_000, token_count=len).tokens
    tiny_budget = empty_tokens + 20

    prompt = build_prompt(
        list(source.collect()), budget_tokens=tiny_budget, token_count=len
    )

    assert prompt.tokens <= tiny_budget
    assert prompt.items_dropped > 0


# --- the new text is the first of the OpenCode fault text to go under pressure --------


def test_progress_text_is_trimmed_before_daemon_fault_items() -> None:
    """Fault band 50 (this source) sits below the daemon's own fault band 100, so under
    budget pressure the tick's real ordering (`collect_items`, highest priority first)
    plus `build_prompt`'s trim-from-the-end drops the progress text first."""
    recent = tuple(iso(_NOW - timedelta(seconds=s)) for s in (10, 20, 30))
    run = _FakeRunningRun(
        "run-1",
        iso(_NOW - timedelta(seconds=900)),
        None,
        identical_call_streak=9,
        identical_call_tool="read",
        tool_failure_times={"shell": recent},
    )
    opencode = _source(_FakeProbe(running=[run]))
    daemon = _FixedSource(
        SnapshotItem(
            source="daemon_state", text="Database connection FAILED.", priority=100
        )
    )
    items = collect_items([opencode, daemon])
    assert items[0].source == "daemon_state"
    assert next(i for i in items if i.source == "opencode_state").priority == 50

    # Exactly the room the daemon fault needs, measured the way the tick measures it.
    template_tokens = len(DEFAULT_TEMPLATE.format(state=NO_PENDING_STATE))
    budget = template_tokens + len(items[0].text)

    prompt = build_prompt(items, budget_tokens=budget, token_count=len)

    assert [item.source for item in prompt.items] == ["daemon_state"]
    assert prompt.items_dropped == len(items) - 1


class _FixedSource:
    name = "daemon_state"

    def __init__(self, item: SnapshotItem) -> None:
        self._item = item

    def collect(self) -> tuple[SnapshotItem, ...]:
        return (self._item,)


# --- the shared signal functions (issue #104) ------------------------------------


def test_stuck_loop_returns_the_streak_only_at_or_past_the_threshold() -> None:
    thresholds = ProgressThresholds(stuck_loop_repeats=5)

    assert (
        stuck_loop(
            _FakeRunningRun("a", None, None, identical_call_streak=4), thresholds
        )
        is None
    )
    assert (
        stuck_loop(
            _FakeRunningRun("a", None, None, identical_call_streak=7), thresholds
        )
        == 7
    )


def test_failing_tool_returns_the_worst_tool_and_its_failure_count() -> None:
    thresholds = ProgressThresholds()
    four = tuple(iso(_NOW - timedelta(seconds=s)) for s in (10, 20, 30, 40))
    three = four[:3]
    run = _FakeRunningRun(
        "a", None, None, tool_failure_times={"read": three, "shell": four}
    )

    assert failing_tool(run, _NOW, thresholds) == ("shell", 4)
    assert failing_tool(_FakeRunningRun("b", None, None), _NOW, thresholds) is None


def test_over_budget_seconds_returns_the_elapsed_time_past_the_limit() -> None:
    thresholds = ProgressThresholds(run_soft_limit_seconds=600)
    old = _FakeRunningRun("a", iso(_NOW - timedelta(seconds=700)), None)
    young = _FakeRunningRun("b", iso(_NOW - timedelta(seconds=600)), None)
    unstarted = _FakeRunningRun("c", None, None)

    assert over_budget_seconds(old, _NOW, thresholds) == 700.0
    assert over_budget_seconds(young, _NOW, thresholds) is None
    assert over_budget_seconds(unstarted, _NOW, thresholds) is None
