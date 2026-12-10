from __future__ import annotations

import json
from pathlib import Path

from ansina.opencode.events import RunEvent, parse_run_event
from ansina.opencode.progress import RunProgress

_FIXTURES = Path(__file__).parent / "fixtures"
_AT = "2026-10-28T12:00:00.000Z"


def _parse(line: str, sequence: int = 0) -> RunEvent:
    event = parse_run_event(line, max_event_bytes=1_000_000, sequence=sequence)
    assert event is not None
    return event


def _replay_cli(name: str) -> RunProgress:
    progress = RunProgress()
    for i, line in enumerate((_FIXTURES / name).read_text().splitlines()):
        progress.observe(_parse(line, i), at=_AT)
    return progress


def _replay_sse(name: str) -> RunProgress:
    progress = RunProgress()
    lines = [
        raw.removeprefix("data: ")
        for raw in (_FIXTURES / name).read_text().splitlines()
        if raw.startswith("data: ")
    ]
    for i, line in enumerate(lines):
        progress.observe(_parse(line, i), at=_AT)
    return progress


def _server(raw_type: str, **data: object) -> RunEvent:
    return _parse(json.dumps({"type": raw_type, "data": data}))


def _server_call(
    call_id: str, name: str, arguments: dict[str, object]
) -> list[RunEvent]:
    """The two events a server tool call starts with: the name, then the call."""
    return [
        _server("session.tool.input.started", id=call_id, name=name),
        _server("session.tool.called", id=call_id, input=arguments),
    ]


def _cli_call(
    name: str, arguments: dict[str, object], *, status: str = "completed"
) -> RunEvent:
    part = {
        "id": "call_1",
        "tool": name,
        "state": {"status": status, "input": arguments},
    }
    return _parse(json.dumps({"type": "tool_use", "part": part}))


def _feed(progress: RunProgress, events: list[RunEvent], *, at: str = _AT) -> None:
    for event in events:
        progress.observe(event, at=at)


# --- the committed captures --------------------------------------------------------


def test_the_server_capture_with_a_denied_read_yields_one_failure_and_no_loop() -> None:
    progress = _replay_sse("sse_tool_denied.txt")

    # Two reads with different arguments: not a repeat. One was denied.
    assert progress.identical_call_streak == 1
    assert progress.identical_call_tool == "read"
    assert progress.tool_failure_times == {"read": (_AT,)}
    assert progress.edit_calls == 0


def test_the_cli_capture_with_two_different_tools_is_not_a_loop() -> None:
    progress = _replay_cli("cli_tool_use.jsonl")

    assert progress.identical_call_streak == 1
    assert progress.identical_call_tool == "shell"
    assert progress.tool_failure_times == {}
    assert progress.edit_calls == 0


def test_the_cli_capture_with_a_denied_call_counts_it_as_a_failure() -> None:
    progress = _replay_cli("cli_permission_denied.jsonl")

    assert progress.identical_call_streak == 1
    assert progress.tool_failure_times == {"read": (_AT,)}


def test_a_capture_without_tool_events_has_no_progress_state() -> None:
    progress = _replay_sse("sse_succeeded.txt")

    assert progress.identical_call_streak == 0
    assert progress.identical_call_tool is None
    assert progress.tool_failure_times == {}
    assert progress.edit_calls == 0


# --- stuck loop --------------------------------------------------------------------


def test_a_synthetic_stuck_loop_builds_the_streak() -> None:
    progress = RunProgress()

    for i in range(6):
        _feed(progress, _server_call(f"c{i}", "read", {"path": "a.txt"}))

    assert progress.identical_call_streak == 6
    assert progress.identical_call_tool == "read"
    assert progress.tool_calls == 6


def test_a_healthy_run_never_builds_a_streak() -> None:
    progress = RunProgress()

    for i, path in enumerate(["a.txt", "b.txt", "c.txt", "d.txt"]):
        _feed(progress, _server_call(f"c{i}", "read", {"path": path}))

    assert progress.identical_call_streak == 1


def test_a_different_call_resets_the_streak() -> None:
    progress = RunProgress()
    for i in range(3):
        _feed(progress, _server_call(f"c{i}", "read", {"path": "a.txt"}))
    assert progress.identical_call_streak == 3

    _feed(progress, _server_call("other", "shell", {"command": "ls"}))

    assert progress.identical_call_streak == 1
    assert progress.identical_call_tool == "shell"


def test_argument_key_order_does_not_change_the_call() -> None:
    progress = RunProgress()

    _feed(progress, _server_call("c1", "grep", {"pattern": "x", "path": "."}))
    _feed(progress, _server_call("c2", "grep", {"path": ".", "pattern": "x"}))

    assert progress.identical_call_streak == 2


def test_the_cli_path_builds_the_same_streak() -> None:
    progress = RunProgress()

    _feed(progress, [_cli_call("read", {"path": "a.txt"}) for _ in range(4)])

    assert progress.identical_call_streak == 4


def test_a_call_whose_tool_is_unknown_is_not_tracked() -> None:
    """The server names a tool only on `input.started`; a `called` for an id that
    was never named cannot be attributed, so it builds neither a streak nor an edit
    count."""
    progress = RunProgress()

    progress.observe(_server("session.tool.called", id="x", input={"a": 1}), at=_AT)

    assert progress.identical_call_streak == 0
    assert progress.edit_calls == 0


def test_a_tool_event_with_no_call_id_is_not_tracked() -> None:
    progress = RunProgress()

    progress.observe(_server("session.tool.input.started", name="read"), at=_AT)
    progress.observe(_server("session.tool.called", input={"a": 1}), at=_AT)

    assert progress.identical_call_streak == 0


# --- tool failures -----------------------------------------------------------------


def test_failures_are_recorded_per_tool_with_their_timestamps() -> None:
    progress = RunProgress()

    for i, at in enumerate(["2026-10-28T12:00:01.000Z", "2026-10-28T12:00:02.000Z"]):
        call = _server_call(f"c{i}", "shell", {"command": f"x{i}"})
        _feed(progress, call, at=at)
        progress.observe(
            _server(
                "session.tool.failed",
                id=f"c{i}",
                error={"type": "exec", "message": "no"},
            ),
            at=at,
        )
    _feed(progress, _server_call("w", "write", {"path": "f"}))
    progress.observe(
        _server("session.tool.failed", id="w", error={"type": "exec"}), at=_AT
    )

    assert progress.tool_failure_times == {
        "shell": ("2026-10-28T12:00:01.000Z", "2026-10-28T12:00:02.000Z"),
        "write": (_AT,),
    }


def test_a_successful_call_is_not_a_failure() -> None:
    progress = RunProgress()

    _feed(progress, _server_call("c1", "read", {"path": "a"}))
    progress.observe(_server("session.tool.success", id="c1"), at=_AT)

    assert progress.tool_failure_times == {}


def test_a_cli_tool_error_that_is_not_a_denial_is_a_failure() -> None:
    progress = RunProgress()

    progress.observe(_cli_call("shell", {"command": "false"}, status="error"), at=_AT)

    assert progress.tool_failure_times == {"shell": (_AT,)}


def test_a_failure_of_an_unnamed_tool_is_ignored() -> None:
    progress = RunProgress()

    progress.observe(
        _server("session.tool.failed", id="ghost", error={"type": "x"}), at=_AT
    )

    assert progress.tool_failure_times == {}


def test_failure_history_is_bounded_per_tool() -> None:
    progress = RunProgress()

    for i in range(100):
        progress.observe(_cli_call("shell", {"n": i}, status="error"), at=f"{i:04d}")

    times = progress.tool_failure_times["shell"]
    assert len(times) == 32
    assert times[-1] == "0099"


def test_the_tool_failure_times_property_is_a_copy() -> None:
    progress = RunProgress()
    progress.observe(_cli_call("shell", {}, status="error"), at=_AT)

    progress.tool_failure_times  # noqa: B018 - read, then mutate the returned copy
    snapshot = dict(progress.tool_failure_times)
    progress.observe(_cli_call("shell", {}, status="error"), at=_AT)

    assert snapshot == {"shell": (_AT,)}
    assert progress.tool_failure_times == {"shell": (_AT, _AT)}


def test_a_resolved_call_forgets_its_name() -> None:
    """The id -> name map must not grow for the whole run: a call's name is dropped
    when its result arrives, so a reused id is not mis-attributed."""
    progress = RunProgress()
    _feed(progress, _server_call("c1", "read", {"path": "a"}))
    progress.observe(_server("session.tool.success", id="c1"), at=_AT)

    progress.observe(_server("session.tool.called", id="c1", input={"x": 1}), at=_AT)

    assert progress.identical_call_streak == 1  # only the first call was tracked


# --- edit/write calls --------------------------------------------------------------


def test_edit_and_write_calls_are_counted_and_other_tools_are_not() -> None:
    progress = RunProgress()

    _feed(progress, _server_call("a", "edit", {"path": "f", "n": 1}))
    _feed(progress, _server_call("b", "write", {"path": "g"}))
    _feed(progress, _server_call("c", "read", {"path": "f"}))
    progress.observe(_cli_call("edit", {"path": "h"}), at=_AT)

    assert progress.edit_calls == 3


def test_an_edit_that_was_denied_is_still_an_edit_call() -> None:
    progress = RunProgress()

    progress.observe(_cli_call("edit", {"path": "f"}, status="error"), at=_AT)

    assert progress.edit_calls == 1
    assert progress.tool_failure_times == {"edit": (_AT,)}


def test_an_event_without_tool_facts_is_ignored() -> None:
    progress = RunProgress()

    progress.observe(_parse(json.dumps({"type": "text", "part": {}})), at=_AT)

    assert (progress.identical_call_streak, progress.edit_calls) == (0, 0)
