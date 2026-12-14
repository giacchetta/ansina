from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from ansina.logging.redaction import clear_secrets, register_secret
from ansina.opencode.events import (
    RunEvent,
    RunEventType,
    RunOutcome,
    RunRequest,
    RunStatus,
    ToolFacts,
    _truncate_utf8,
    parse_run_event,
    tally,
)

_FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _clear_redaction_registry() -> Iterator[None]:
    """`ansina.logging.redaction`'s registered-secret set is process-global —
    clear it before and after every test here so a secret registered by one
    test can never leak into another's assertions. Local to this file (not
    the shared `tests/unit/logging/conftest.py` fixture, which is scoped to
    that directory only), the same locally-register-and-clear shape
    `tests/unit/telemetry/test_log_mirror.py` already uses.
    """
    clear_secrets()
    yield
    clear_secrets()


# --- parse_run_event --------------------------------------------------------


def test_blank_line_returns_none() -> None:
    assert parse_run_event("", max_event_bytes=1024, sequence=0) is None


def test_whitespace_only_line_returns_none() -> None:
    assert parse_run_event("   \n", max_event_bytes=1024, sequence=0) is None


def test_non_json_line_returns_none() -> None:
    assert parse_run_event("not json at all", max_event_bytes=1024, sequence=0) is None


def test_json_array_line_returns_none() -> None:
    """A valid JSON document that isn't an object has no `type`/`event` key
    to classify by — treated the same as unparseable, not a crash.
    """
    assert parse_run_event("[1, 2, 3]", max_event_bytes=1024, sequence=0) is None


def test_json_scalar_line_returns_none() -> None:
    assert parse_run_event("42", max_event_bytes=1024, sequence=0) is None


def test_unrecognized_object_normalizes_to_other_with_raw_type_preserved() -> None:
    """A `type` the table does not know (`tool_call` is not a real OpenCode
    type) normalizes to `OTHER`, but `raw_type` still carries the real,
    as-emitted string, so no information is lost.
    """
    line = json.dumps({"type": "tool_call", "detail": "ls -la"})

    event = parse_run_event(line, max_event_bytes=1024, sequence=3)

    assert event is not None
    assert event.type is RunEventType.OTHER
    assert event.raw_type == "tool_call"
    assert event.sequence == 3
    assert "tool_call" in event.payload


def test_falls_back_to_event_key_when_type_is_absent() -> None:
    line = json.dumps({"event": "server.connected"})

    event = parse_run_event(line, max_event_bytes=1024, sequence=0)

    assert event is not None
    assert event.raw_type == "server.connected"


def test_type_key_takes_priority_over_event_key() -> None:
    line = json.dumps({"type": "a", "event": "b"})

    event = parse_run_event(line, max_event_bytes=1024, sequence=0)

    assert event is not None
    assert event.raw_type == "a"


def test_non_string_type_falls_back_to_event_key() -> None:
    line = json.dumps({"type": 123, "event": "b"})

    event = parse_run_event(line, max_event_bytes=1024, sequence=0)

    assert event is not None
    assert event.raw_type == "b"


def test_no_type_or_event_key_yields_empty_raw_type() -> None:
    line = json.dumps({"detail": "nothing recognizable here"})

    event = parse_run_event(line, max_event_bytes=1024, sequence=0)

    assert event is not None
    assert event.raw_type == ""
    assert event.type is RunEventType.OTHER


def test_payload_is_truncated_to_max_event_bytes() -> None:
    line = json.dumps({"type": "x", "detail": "a" * 1000})

    event = parse_run_event(line, max_event_bytes=32, sequence=0)

    assert event is not None
    assert len(event.payload.encode("utf-8")) <= 32


def test_payload_untruncated_when_within_budget() -> None:
    line = json.dumps({"type": "x"})

    event = parse_run_event(line, max_event_bytes=4096, sequence=0)

    assert event is not None
    assert event.payload == line


def test_payload_redacts_a_registered_secret() -> None:
    register_secret("sk-super-secret-value")
    line = json.dumps({"type": "x", "token": "sk-super-secret-value"})

    event = parse_run_event(line, max_event_bytes=4096, sequence=0)

    assert event is not None
    assert "sk-super-secret-value" not in event.payload


def test_classification_uses_the_untruncated_original_line() -> None:
    """A `max_event_bytes` small enough that truncating the raw text *before*
    parsing would cut this line mid-object (landing inside the `"pad"` string
    value, making it invalid JSON) must not make this line "malformed" —
    parsing happens against the original, untruncated text; only the
    `payload` that ends up on the returned event is capped afterward.
    """
    line = json.dumps({"type": "a", "pad": "x" * 100})
    assert len(line.encode("utf-8")) > 8  # the whole line exceeds the cap below

    event = parse_run_event(line, max_event_bytes=8, sequence=0)

    assert event is not None
    assert len(event.payload.encode("utf-8")) <= 8


# --- _truncate_utf8 (direct, for the UTF-8 boundary-safety edge case) ------


def test_truncate_utf8_returns_text_unchanged_when_within_budget() -> None:
    assert _truncate_utf8("hello", max_bytes=100) == "hello"


def test_truncate_utf8_drops_a_multibyte_char_split_at_the_boundary() -> None:
    """ "é" is 2 UTF-8 bytes (0xC3 0xA9) — truncating to 1 byte must not split
    it and raise; `errors="ignore"` drops the incomplete trailing byte.
    """
    text = "aé"  # b"a\xc3\xa9"

    truncated = _truncate_utf8(text, max_bytes=2)

    assert truncated == "a"
    # Never raises, and the result is always valid text.
    truncated.encode("utf-8")


# --- RunRequest --------------------------------------------------------------


def test_run_request_defaults() -> None:
    request = RunRequest(prompt="hello")

    assert request.prompt == "hello"
    assert request.session_id is None
    assert request.continue_last is False
    assert request.fork is False
    assert request.model is None
    assert request.agent is None
    assert request.auto_approve is None


def test_run_request_rejects_session_id_and_continue_last_together() -> None:
    with pytest.raises(ValueError, match="mutually exclusive"):
        RunRequest(prompt="hi", session_id="abc", continue_last=True)


def test_run_request_rejects_fork_with_neither_session_id_nor_continue() -> None:
    with pytest.raises(ValueError, match="fork=True requires"):
        RunRequest(prompt="hi", fork=True)


def test_run_request_accepts_fork_with_session_id() -> None:
    request = RunRequest(prompt="hi", session_id="abc", fork=True)

    assert request.fork is True


def test_run_request_accepts_fork_with_continue_last() -> None:
    request = RunRequest(prompt="hi", continue_last=True, fork=True)

    assert request.fork is True


# --- RunEventType / RunStatus / RunOutcome / RunEvent -----------------------


def test_run_event_type_other_value() -> None:
    assert RunEventType.OTHER.value == "other"


def test_run_status_values() -> None:
    assert RunStatus.COMPLETED.value == "completed"
    assert RunStatus.FAILED.value == "failed"
    assert RunStatus.TIMEOUT.value == "timeout"


def test_run_outcome_defaults() -> None:
    outcome = RunOutcome(
        status=RunStatus.COMPLETED,
        exit_code=0,
        events_emitted=3,
        events_skipped=0,
        duration_seconds=1.5,
    )

    assert outcome.truncated is False
    assert outcome.error is None


def test_run_event_fields() -> None:
    event = RunEvent(type=RunEventType.OTHER, raw_type="x", payload="{}", sequence=5)

    assert event.type is RunEventType.OTHER
    assert event.raw_type == "x"
    assert event.payload == "{}"
    assert event.sequence == 5


# --- classification against real captures (issue #90) ----------------------------


def _cli_lines(name: str) -> list[str]:
    return (_FIXTURES / name).read_text().splitlines()


def _sse_lines(name: str, *, session_id: str | None = None) -> list[str]:
    """The `data:` JSON lines of an SSE capture, optionally only one session's."""
    lines = [
        raw.removeprefix("data: ")
        for raw in (_FIXTURES / name).read_text().splitlines()
        if raw.startswith("data: ")
    ]
    if session_id is None:
        return lines
    return [
        ln
        for ln in lines
        if json.loads(ln).get("data", {}).get("sessionID") == session_id
    ]


def _replay(lines: list[str]) -> list[RunEvent]:
    events = [
        parse_run_event(line, max_event_bytes=1_000_000, sequence=i)
        for i, line in enumerate(lines)
    ]
    assert all(event is not None for event in events)
    return [event for event in events if event is not None]


def _totals(events: list[RunEvent]) -> tuple[int, int]:
    pairs = [tally(event) for event in events]
    return sum(p[0] for p in pairs), sum(p[1] for p in pairs)


def test_cli_capture_with_tool_calls_is_classified_and_counted() -> None:
    events = _replay(_cli_lines("cli_tool_use.jsonl"))

    assert [(e.raw_type, e.type) for e in events] == [
        ("step_start", RunEventType.OTHER),
        ("tool_use", RunEventType.TOOL_CALL),
        ("tool_use", RunEventType.TOOL_CALL),
        ("step_finish", RunEventType.OTHER),
        ("step_start", RunEventType.OTHER),
        ("text", RunEventType.TEXT),
    ]
    assert _totals(events) == (2, 0)


def test_cli_capture_with_a_denied_tool_call_counts_a_call_and_a_denial() -> None:
    events = _replay(_cli_lines("cli_permission_denied.jsonl"))

    denied = [e for e in events if e.type is RunEventType.PERMISSION_DENIED]
    assert len(denied) == 1 and denied[0].raw_type == "tool_use"
    assert _totals(events) == (1, 1)


def test_sse_capture_with_a_denied_tool_counts_each_call_once() -> None:
    lines = _sse_lines("sse_tool_denied.txt")
    session_id = json.loads(next(ln for ln in lines if '"session.created"' in ln))[
        "data"
    ]["sessionID"]
    events = _replay(_sse_lines("sse_tool_denied.txt", session_id=session_id))

    by_type = [e.type for e in events if e.raw_type.startswith("session.tool.")]
    assert RunEventType.PERMISSION_DENIED in by_type
    assert RunEventType.TOOL_RESULT in by_type  # the allowed read's success
    # Two calls were made (one allowed, one denied); the denial is not a third.
    assert _totals(events) == (2, 1)


def test_sse_text_and_terminal_events_are_classified() -> None:
    succeeded = _replay(_sse_lines("sse_succeeded.txt"))
    failed = _replay(_sse_lines("sse_failed.txt"))

    assert {e.raw_type for e in succeeded if e.type is RunEventType.TEXT} == {
        "session.text.ended"
    }
    assert [e.type for e in failed if e.raw_type == "session.execution.failed"] == [
        RunEventType.ERROR
    ]
    assert _totals(succeeded) == (0, 0)


@pytest.mark.parametrize(
    "payload",
    [
        # A tool failure that is not a denial stays a plain result.
        {"type": "session.tool.failed", "data": {"error": {"type": "other"}}},
        {"type": "session.tool.failed", "data": "not-a-dict"},
        {"type": "session.tool.failed"},
        # CLI: error status without the denial prefix, a non-string error, a
        # non-error status that nonetheless carries the prefix.
        {"type": "tool_use", "part": {"state": {"status": "error", "error": "boom"}}},
        {"type": "tool_use", "part": {"state": {"status": "error", "error": 1}}},
        {
            "type": "tool_use",
            "part": {"state": {"status": "completed", "error": "Permission denied"}},
        },
    ],
)
def test_non_denials_are_never_classified_as_permission_denied(
    payload: dict[str, object],
) -> None:
    event = parse_run_event(json.dumps(payload), max_event_bytes=4096, sequence=0)

    assert event is not None
    assert event.type is not RunEventType.PERMISSION_DENIED


def test_a_denial_shape_on_an_unrelated_type_is_not_a_denial() -> None:
    line = json.dumps(
        {"type": "text", "data": {"error": {"type": "permission.rejected"}}}
    )

    event = parse_run_event(line, max_event_bytes=4096, sequence=0)

    assert event is not None and event.type is RunEventType.TEXT


def test_tally_of_unclassified_and_result_events_is_zero() -> None:
    for event_type in (
        RunEventType.OTHER,
        RunEventType.TOOL_RESULT,
        RunEventType.ERROR,
    ):
        event = RunEvent(type=event_type, raw_type="x", payload="{}", sequence=0)
        assert tally(event) == (0, 0)


# --- issue #96: RunEvent.session_id -------------------------------------------------


def test_session_id_comes_from_the_sse_data_field() -> None:
    line = next(
        raw[len("data:") :].strip()
        for raw in (_FIXTURES / "sse_succeeded.txt").read_text().splitlines()
        if raw.startswith("data:") and '"sessionID"' in raw
    )

    event = parse_run_event(line, max_event_bytes=65_536, sequence=0)

    assert event is not None
    assert event.session_id == "ses_dc32cc8bcffecw0xOq2EYeGykk"


def test_session_id_survives_payload_truncation() -> None:
    line = json.dumps({"type": "x", "data": {"sessionID": "ses_1"}, "pad": "a" * 500})

    event = parse_run_event(line, max_event_bytes=32, sequence=0)

    assert event is not None
    assert event.session_id == "ses_1"


@pytest.mark.parametrize(
    "line",
    [
        '{"type": "x"}',
        '{"type": "x", "sessionID": "ses_cli_shape_is_not_read"}',
        '{"type": "x", "data": {"sessionID": ""}}',
        '{"type": "x", "data": {"sessionID": 7}}',
        '{"type": "x", "data": "not-a-dict"}',
        '{"type": "x", "data": {"sessionID": null}}',
    ],
)
def test_session_id_is_none_when_absent_or_not_a_string(line: str) -> None:
    event = parse_run_event(line, max_event_bytes=65_536, sequence=0)

    assert event is not None
    assert event.session_id is None


# --- issue #103: ToolFacts ------------------------------------------------------------


def _tool_events(lines: list[str]) -> list[tuple[str, ToolFacts | None]]:
    return [(e.raw_type, e.tool) for e in _replay(lines)]


def test_the_server_splits_one_call_across_events_and_each_carries_its_part() -> None:
    session_id = "ses_dc2df8f07ffeSTnE9F4juBbeZt"
    events = _tool_events(_sse_lines("sse_tool_denied.txt", session_id=session_id))
    tool_events = [(raw, facts) for raw, facts in events if facts is not None]

    named = [f for raw, f in tool_events if raw == "session.tool.input.started"]
    called = [f for raw, f in tool_events if raw == "session.tool.called"]
    failed = [f for raw, f in tool_events if raw == "session.tool.failed"]
    succeeded = [f for raw, f in tool_events if raw == "session.tool.success"]
    assert [f.name for f in named] == ["read", "read"]
    assert all(f.call_id and f.args_hash is None for f in named)
    assert len(called) == 2 and all(f.name is None and f.args_hash for f in called)
    # The two reads have different arguments, so their hashes differ.
    assert called[0].args_hash != called[1].args_hash
    assert [f.failed for f in failed] == [True]
    assert [f.failed for f in succeeded] == [False]
    # Results carry only the call id.
    assert failed[0].name is None and failed[0].args_hash is None


def test_the_cli_carries_everything_on_one_line() -> None:
    events = _tool_events(_cli_lines("cli_tool_use.jsonl"))

    facts = [f for raw, f in events if raw == "tool_use"]
    assert [f.name for f in facts if f is not None] == ["read", "shell"]
    assert all(f is not None and f.call_id and f.args_hash for f in facts)
    assert not any(f is not None and f.failed for f in facts)


def test_a_denied_cli_call_is_a_failed_tool_call() -> None:
    events = _tool_events(_cli_lines("cli_permission_denied.jsonl"))

    (facts,) = [f for raw, f in events if raw == "tool_use"]
    assert facts is not None and facts.failed and facts.name == "read"


def test_events_that_are_not_tool_events_carry_no_tool_facts() -> None:
    for raw, facts in _tool_events(_sse_lines("sse_succeeded.txt")):
        assert facts is None, raw


def test_a_tool_call_with_no_arguments_has_no_args_hash() -> None:
    line = json.dumps({"type": "session.tool.called", "data": {"id": "x"}})

    event = parse_run_event(line, max_event_bytes=1024, sequence=0)

    assert event is not None and event.tool == ToolFacts(call_id="x")


def test_tool_facts_survive_a_payload_truncated_below_the_arguments() -> None:
    """Classification and tool facts come from the untruncated parse, like the type."""
    line = json.dumps(
        {
            "type": "session.tool.called",
            "data": {"id": "x", "input": {"path": "a" * 500}},
        }
    )

    event = parse_run_event(line, max_event_bytes=40, sequence=0)

    assert event is not None
    assert len(event.payload) <= 40
    assert event.tool is not None and event.tool.args_hash


def test_the_arguments_themselves_are_never_kept() -> None:
    line = json.dumps(
        {
            "type": "session.tool.called",
            "data": {"id": "x", "input": {"path": "very-secret-path"}},
        }
    )

    event = parse_run_event(line, max_event_bytes=65_536, sequence=0)

    assert event is not None and event.tool is not None
    assert "very-secret-path" not in repr(event.tool)


@pytest.mark.parametrize("bad", [None, 7, "", {"x": 1}])
def test_a_non_string_or_empty_id_and_name_become_none(bad: object) -> None:
    line = json.dumps(
        {"type": "session.tool.input.started", "data": {"id": bad, "name": bad}}
    )

    event = parse_run_event(line, max_event_bytes=1024, sequence=0)

    assert event is not None and event.tool == ToolFacts()
