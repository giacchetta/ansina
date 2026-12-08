"""`OpencodeHttpRunner` against `httpx.MockTransport` serving the SSE captures in
`fixtures/` (recorded from a real OpenCode v2.1.4 server; see the module docstring of
`ansina.opencode.http_runner` for what they pin).
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from ansina.config.settings import OpencodeSettings, Settings, TelemetrySettings
from ansina.errors import OpencodeBusyError, OpencodeRunFailedError
from ansina.opencode.events import (
    CompactOutcome,
    RunEvent,
    RunEventType,
    RunRequest,
    RunStatus,
)
from ansina.opencode.http_runner import OpencodeHttpRunner
from ansina.opencode.runner import AgentRunner
from ansina.opencode.server import process_password

_FIXTURES = Path(__file__).parent / "fixtures"


def _settings(tmp_path: Path, **opencode_kwargs: Any) -> Settings:
    opencode_kwargs.setdefault("workspace_dir", tmp_path / "workspace")
    return Settings(
        telemetry=TelemetrySettings(enabled=True),
        opencode=OpencodeSettings(enabled=True, **opencode_kwargs),
    )


def _fixture(name: str) -> str:
    return (_FIXTURES / name).read_text()


def _data(event_type: str, session_id: str | None, **data: Any) -> str:
    body = dict(data)
    if session_id is not None:
        body["sessionID"] = session_id
    return f"data: {json.dumps({'id': 'evt_x', 'type': event_type, 'data': body})}\n\n"


def _session_events(sse: str, session_id: str) -> list[dict[str, Any]]:
    events = [json.loads(b[6:]) for b in sse.split("\n\n") if b.startswith("data: ")]
    return [e for e in events if e.get("data", {}).get("sessionID") == session_id]


def _fixture_session_id(sse: str) -> str:
    for block in sse.split("\n\n"):
        if block.startswith("data: "):
            event = json.loads(block[6:])
            if event["type"] == "session.created":
                return str(event["data"]["sessionID"])
    raise AssertionError("fixture has no session.created")


class _HangingStream(httpx.AsyncByteStream):
    """Serves `prefix`, then never ends — a live SSE connection with nothing more
    to say, so only the runner's own deadline or cancellation can end the run.
    """

    def __init__(self, prefix: str) -> None:
        self._prefix = prefix

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._prefix.encode()
        await asyncio.sleep(3600)


class _Server:
    """A scriptable stand-in for the OpenCode server: records every request and
    answers the routes the runner uses. `event_body` is what `GET /api/event`
    streams; everything else is overridable per test.
    """

    def __init__(
        self,
        event_body: str | httpx.AsyncByteStream,
        *,
        session_id: str = "ses_test",
        prompt_status: int = 200,
        interrupt: Callable[[httpx.Request], httpx.Response] | None = None,
    ) -> None:
        self.event_body = event_body
        self.session_id = session_id
        self.prompt_status = prompt_status
        self.interrupt = interrupt
        self.requests: list[httpx.Request] = []
        self.overrides: dict[tuple[str, str], httpx.Response] = {}

    def paths(self) -> list[str]:
        return [f"{r.method} {r.url.path}" for r in self.requests]

    def body(self, method: str, path: str) -> Any:
        (request,) = [
            r for r in self.requests if r.method == method and r.url.path == path
        ]
        return json.loads(request.content)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path)
        if key in self.overrides:
            return self.overrides[key]
        path = request.url.path
        if request.method == "POST" and path == "/api/session":
            return httpx.Response(200, json={"data": {"id": self.session_id}})
        if request.method == "GET" and path == "/api/event":
            if isinstance(self.event_body, str):
                return httpx.Response(200, content=self.event_body.encode())
            return httpx.Response(200, stream=self.event_body)
        if path.endswith("/prompt"):
            return httpx.Response(self.prompt_status, json={"data": {}})
        if path.endswith("/interrupt"):
            if self.interrupt is not None:
                return self.interrupt(request)
            return httpx.Response(200, json={"interrupted": True})
        return httpx.Response(200, json={"data": {"id": self.session_id}})


def _runner(
    tmp_path: Path, server: _Server, **opencode_kwargs: Any
) -> OpencodeHttpRunner:
    return OpencodeHttpRunner(
        _settings(tmp_path, **opencode_kwargs),
        transport=httpx.MockTransport(server),
        password=lambda: "pw-test",
    )


async def _run(
    runner: OpencodeHttpRunner, request: RunRequest | None = None
) -> tuple[RunStatus, list[RunEvent], Any]:
    events: list[RunEvent] = []
    outcome = await runner.run(request or RunRequest(prompt="say hi"), events.append)
    return outcome.status, events, outcome


def test_is_an_agent_runner(tmp_path: Path) -> None:
    assert isinstance(_runner(tmp_path, _Server("")), AgentRunner)


async def test_a_succeeded_turn_completes_and_session_events_are_classified(
    tmp_path: Path,
) -> None:
    sse = _fixture("sse_succeeded.txt")
    sid = _fixture_session_id(sse)
    server = _Server(sse, session_id=sid)

    status, events, outcome = await _run(_runner(tmp_path, server))

    expected = _session_events(sse, sid)
    assert status is RunStatus.COMPLETED
    assert outcome.error is None and outcome.exit_code is None
    # Nothing of the session's is dropped, known-looking or not.
    assert [e.raw_type for e in events] == [e["type"] for e in expected]
    # The shared vocabulary (issue #90): text is classified, the rest stays other.
    assert {e.type for e in events} == {RunEventType.OTHER, RunEventType.TEXT}
    assert [e.sequence for e in events] == list(range(len(expected)))
    assert events[-1].raw_type == "session.execution.succeeded"
    assert "session.text.delta" in {e.raw_type for e in events}
    assert outcome.events_emitted == len(expected)
    assert outcome.events_skipped == 0


async def test_it_subscribes_before_prompting_and_authenticates(
    tmp_path: Path,
) -> None:
    sse = _fixture("sse_succeeded.txt")
    sid = _fixture_session_id(sse)
    server = _Server(sse, session_id=sid)

    await _run(_runner(tmp_path, server, model="ansina/m1", agent="build"))

    assert server.paths() == [
        "POST /api/session",
        "GET /api/event",
        f"POST /api/session/{sid}/prompt",
    ]
    assert server.body("POST", "/api/session") == {
        "model": {"providerID": "ansina", "id": "m1"},
        "agent": "build",
    }
    assert server.body("POST", f"/api/session/{sid}/prompt") == {"text": "say hi"}
    token = base64.b64encode(b"opencode:pw-test").decode()
    assert {r.headers["Authorization"] for r in server.requests} == {f"Basic {token}"}
    assert {r.url.host for r in server.requests} == {"127.0.0.1"}


async def test_the_default_password_is_the_process_password(tmp_path: Path) -> None:
    server = _Server(_fixture("sse_succeeded.txt"))
    runner = OpencodeHttpRunner(
        _settings(tmp_path), transport=httpx.MockTransport(server)
    )

    await _run(runner)

    token = base64.b64encode(f"opencode:{process_password()}".encode()).decode()
    assert server.requests[0].headers["Authorization"] == f"Basic {token}"


async def test_a_failed_turn_reports_the_servers_error(tmp_path: Path) -> None:
    sse = _fixture("sse_failed.txt")
    server = _Server(sse, session_id=_fixture_session_id(sse))

    status, events, outcome = await _run(_runner(tmp_path, server))

    assert status is RunStatus.FAILED
    assert outcome.error == "opencode run failed: Model unavailable: nope/nope"
    assert events[-1].raw_type == "session.execution.failed"


async def test_a_failed_turn_without_an_error_body_still_fails(
    tmp_path: Path,
) -> None:
    sse = _data("session.execution.failed", "ses_test")
    status, _, outcome = await _run(_runner(tmp_path, _Server(sse)))

    assert status is RunStatus.FAILED
    assert outcome.error == "opencode run failed"


async def test_an_interrupt_not_made_by_us_fails_the_run(tmp_path: Path) -> None:
    sse = _fixture("sse_interrupted.txt")
    server = _Server(sse, session_id=_fixture_session_id(sse))

    status, events, outcome = await _run(_runner(tmp_path, server))

    assert status is RunStatus.FAILED
    assert outcome.error == "opencode run was interrupted (reason: user)"
    assert events[-1].raw_type == "session.execution.interrupted"


async def test_events_of_other_sessions_and_the_server_are_not_ours(
    tmp_path: Path,
) -> None:
    sse = (
        _data("server.connected", None)
        + _data("provider.updated", None)
        + _data("session.text.delta", "ses_other")
        + _data("session.execution.succeeded", "ses_other")
        + _data("session.some.future.event", "ses_test", x=1)
        + _data("session.execution.succeeded", "ses_test")
    )

    status, events, outcome = await _run(_runner(tmp_path, _Server(sse)))

    assert status is RunStatus.COMPLETED
    assert [e.raw_type for e in events] == [
        "session.some.future.event",
        "session.execution.succeeded",
    ]
    assert outcome.events_skipped == 0


async def test_unparseable_data_lines_are_counted_as_skipped(tmp_path: Path) -> None:
    sse = (
        _data("server.connected", None)
        + "data: not json\n\n"
        + "data: [1, 2]\n\n"
        + ": heartbeat\n\n"
        + "id: 7\n\n"
        + _data("session.execution.succeeded", "ses_test")
    )

    status, _, outcome = await _run(_runner(tmp_path, _Server(sse)))

    assert status is RunStatus.COMPLETED
    assert outcome.events_skipped == 2


async def test_a_non_object_data_field_is_not_a_session_event(tmp_path: Path) -> None:
    sse = (
        _data("server.connected", None)
        + 'data: {"type": "x", "data": "oops"}\n\n'
        + _data("session.execution.succeeded", "ses_test")
    )

    status, events, _ = await _run(_runner(tmp_path, _Server(sse)))

    assert status is RunStatus.COMPLETED
    assert len(events) == 1


async def test_a_stream_that_ends_early_fails_the_run(tmp_path: Path) -> None:
    sse = _data("server.connected", None) + _data("session.text.delta", "ses_test")

    status, events, outcome = await _run(_runner(tmp_path, _Server(sse)))

    assert status is RunStatus.FAILED
    assert outcome.error == "opencode event stream closed before the run finished"
    assert len(events) == 1


async def test_event_payloads_are_truncated(tmp_path: Path) -> None:
    sse = _data("server.connected", None) + _data(
        "session.text.delta", "ses_test", text="x" * 500
    )
    server = _Server(sse + _data("session.execution.succeeded", "ses_test"))

    _, events, _ = await _run(
        _runner(tmp_path, server, max_event_bytes=64, max_run_output_bytes=10_000)
    )

    assert len(events[0].payload.encode()) <= 64


async def test_a_timeout_interrupts_the_session_and_resolves_to_timeout(
    tmp_path: Path,
) -> None:
    server = _Server(_HangingStream(_data("server.connected", None)))

    status, _, outcome = await _run(_runner(tmp_path, server, run_timeout_seconds=0.2))

    assert status is RunStatus.TIMEOUT
    assert outcome.error == "run exceeded opencode.run_timeout_seconds=0.2"
    assert server.paths()[-1] == "POST /api/session/ses_test/interrupt"


async def test_a_timeout_before_a_session_exists_has_nothing_to_interrupt(
    tmp_path: Path,
) -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    runner = OpencodeHttpRunner(
        _settings(tmp_path, run_timeout_seconds=0.2),
        transport=httpx.MockTransport(_handler),
        password=lambda: "pw",
    )

    status, _, _ = await _run(runner)

    assert status is RunStatus.TIMEOUT


async def test_cancellation_interrupts_the_session_and_propagates(
    tmp_path: Path,
) -> None:
    server = _Server(_HangingStream(_data("server.connected", None)))
    task = asyncio.create_task(_run(_runner(tmp_path, server)))
    for _ in range(100):
        if any(p.endswith("/prompt") for p in server.paths()):
            break
        await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert server.paths()[-1] == "POST /api/session/ses_test/interrupt"


async def test_a_failing_interrupt_never_masks_the_outcome(tmp_path: Path) -> None:
    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("gone", request=request)

    server = _Server(_HangingStream(_data("server.connected", None)), interrupt=_boom)

    status, _, _ = await _run(_runner(tmp_path, server, run_timeout_seconds=0.2))

    assert status is RunStatus.TIMEOUT


async def test_an_unreachable_server_fails_the_run_without_raising(
    tmp_path: Path,
) -> None:
    def _refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    runner = OpencodeHttpRunner(
        _settings(tmp_path),
        transport=httpx.MockTransport(_refuse),
        password=lambda: "pw",
    )

    status, events, outcome = await _run(runner)

    assert status is RunStatus.FAILED
    assert "connection refused" in (outcome.error or "")
    assert events == []


async def test_a_rejected_prompt_fails_and_interrupts(tmp_path: Path) -> None:
    server = _Server(_data("server.connected", None), prompt_status=409)

    status, _, outcome = await _run(_runner(tmp_path, server))

    assert status is RunStatus.FAILED
    assert "409" in (outcome.error or "")
    assert server.paths()[-1] == "POST /api/session/ses_test/interrupt"


async def test_a_rejected_event_subscription_fails_without_interrupting(
    tmp_path: Path,
) -> None:
    server = _Server("")
    server.overrides[("GET", "/api/event")] = httpx.Response(401, json={})

    status, _, outcome = await _run(_runner(tmp_path, server))

    assert status is RunStatus.FAILED
    assert "401" in (outcome.error or "")
    assert not any(p.endswith("/interrupt") for p in server.paths())


async def test_the_output_cap_interrupts_and_marks_truncation(tmp_path: Path) -> None:
    sse = _data("server.connected", None) + _data(
        "session.text.delta", "ses_test", text="y" * 400
    )
    server = _Server(sse)

    status, events, outcome = await _run(
        _runner(tmp_path, server, max_event_bytes=100, max_run_output_bytes=200)
    )

    assert status is RunStatus.FAILED
    assert outcome.truncated is True
    assert "max_run_output_bytes=200" in (outcome.error or "")
    assert events == []
    assert server.paths()[-1] == "POST /api/session/ses_test/interrupt"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=[1]),
        httpx.Response(200, json={"data": {}}),
        httpx.Response(200, json={"data": {"id": ""}}),
    ],
)
async def test_a_malformed_session_create_response_fails_the_run(
    tmp_path: Path, response: httpx.Response
) -> None:
    server = _Server("")
    server.overrides[("POST", "/api/session")] = response

    status, _, outcome = await _run(_runner(tmp_path, server))

    assert status is RunStatus.FAILED
    assert outcome.error is not None


async def test_a_model_without_a_provider_fails_the_run(tmp_path: Path) -> None:
    status, _, outcome = await _run(_runner(tmp_path, _Server(""), model="just-a-name"))

    assert status is RunStatus.FAILED
    assert "just-a-name" in (outcome.error or "")


async def test_a_request_model_and_agent_override_the_configured_ones(
    tmp_path: Path,
) -> None:
    server = _Server(_data("session.execution.succeeded", "ses_test"))
    request = RunRequest(prompt="p", model="acme/big", agent="plan")

    await _run(_runner(tmp_path, server, model="ansina/m1", agent="build"), request)

    assert server.body("POST", "/api/session") == {
        "model": {"providerID": "acme", "id": "big"},
        "agent": "plan",
    }


async def test_no_model_or_agent_creates_a_bare_session(tmp_path: Path) -> None:
    server = _Server(_data("session.execution.succeeded", "ses_test"))

    await _run(_runner(tmp_path, server))

    assert server.body("POST", "/api/session") == {}


async def test_session_id_reuses_that_session_and_applies_model_and_agent(
    tmp_path: Path,
) -> None:
    server = _Server(
        _data("server.connected", None)
        + _data("session.execution.succeeded", "ses_old"),
        session_id="ses_unused",
    )
    request = RunRequest(prompt="p", session_id="ses_old")

    status, _, _ = await _run(
        _runner(tmp_path, server, model="ansina/m1", agent="build"), request
    )

    assert status is RunStatus.COMPLETED
    assert server.paths() == [
        "POST /api/session/ses_old/agent",
        "POST /api/session/ses_old/model",
        "GET /api/event",
        "POST /api/session/ses_old/prompt",
    ]
    assert server.body("POST", "/api/session/ses_old/model") == {
        "model": {"providerID": "ansina", "id": "m1"}
    }
    assert server.body("POST", "/api/session/ses_old/agent") == {"agent": "build"}


async def test_session_id_without_model_or_agent_just_prompts(tmp_path: Path) -> None:
    server = _Server(
        _data("server.connected", None)
        + _data("session.execution.succeeded", "ses_old")
    )

    await _run(_runner(tmp_path, server), RunRequest(prompt="p", session_id="ses_old"))

    assert server.paths() == ["GET /api/event", "POST /api/session/ses_old/prompt"]


async def test_fork_continues_in_a_forked_session(tmp_path: Path) -> None:
    server = _Server(
        _data("server.connected", None)
        + _data("session.execution.succeeded", "ses_fork"),
        session_id="ses_fork",
    )
    request = RunRequest(prompt="p", session_id="ses_old", fork=True)

    status, _, _ = await _run(_runner(tmp_path, server), request)

    assert status is RunStatus.COMPLETED
    assert server.paths()[0] == "POST /api/session/ses_old/fork"
    assert server.paths()[-1] == "POST /api/session/ses_fork/prompt"


async def test_forking_an_empty_session_fails_the_run(tmp_path: Path) -> None:
    """A real v2.1.4 server refuses to fork a session with no history (400,
    `empty_session`, `fork_empty_session.json`); the run fails, it does not raise.
    """
    server = _Server("")
    server.overrides[("POST", "/api/session/ses_old/fork")] = httpx.Response(
        400, text=_fixture("fork_empty_session.json")
    )
    request = RunRequest(prompt="p", session_id="ses_old", fork=True)

    status, _, outcome = await _run(_runner(tmp_path, server), request)

    assert status is RunStatus.FAILED
    assert "400" in outcome.error
    assert not any(path.endswith("/prompt") for path in server.paths())


async def test_continue_last_uses_the_newest_session(tmp_path: Path) -> None:
    server = _Server(
        _data("server.connected", None)
        + _data("session.execution.succeeded", "ses_new")
    )
    server.overrides[("GET", "/api/session")] = httpx.Response(
        200, json={"data": [{"id": "ses_new"}, {"id": "ses_older"}]}
    )

    status, _, _ = await _run(
        _runner(tmp_path, server), RunRequest(prompt="p", continue_last=True)
    )

    assert status is RunStatus.COMPLETED
    assert server.requests[0].url.params["limit"] == "1"
    assert server.paths()[-1] == "POST /api/session/ses_new/prompt"


@pytest.mark.parametrize(
    "listing",
    [
        httpx.Response(200, json={"data": []}),
        httpx.Response(200, json={"data": "nope"}),
        httpx.Response(200, json={"data": [{"name": "no id"}]}),
    ],
)
async def test_continue_last_with_nothing_to_continue_fails(
    tmp_path: Path, listing: httpx.Response
) -> None:
    server = _Server("")
    server.overrides[("GET", "/api/session")] = listing

    status, _, outcome = await _run(
        _runner(tmp_path, server), RunRequest(prompt="p", continue_last=True)
    )

    assert status is RunStatus.FAILED
    assert outcome.error is not None


async def test_an_oversized_prompt_is_refused_before_any_request(
    tmp_path: Path,
) -> None:
    server = _Server("")
    runner = _runner(tmp_path, server, max_prompt_chars=10)

    with pytest.raises(OpencodeRunFailedError):
        await runner.run(RunRequest(prompt="x" * 11), lambda _event: None)

    assert server.requests == []


async def test_a_full_backlog_is_refused_with_busy(tmp_path: Path) -> None:
    server = _Server(_HangingStream(_data("server.connected", None)))
    runner = _runner(tmp_path, server, max_concurrent_runs=1, queue_max_depth=1)
    first = asyncio.create_task(_run(runner))
    for _ in range(100):
        if any(p.endswith("/prompt") for p in server.paths()):
            break
        await asyncio.sleep(0.01)

    with pytest.raises(OpencodeBusyError):
        await runner.run(RunRequest(prompt="second"), lambda _event: None)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    # The slot is released by the cancelled run: a further run is admitted again.
    server.event_body = _data("session.execution.succeeded", "ses_test")
    status, _, _ = await _run(runner)
    assert status is RunStatus.COMPLETED


def test_every_route_the_runner_calls_is_in_the_pinned_openapi_capture() -> None:
    """The capture is the contract: `GET /openapi.json` of a real OpenCode v2.1.4
    server (self-described as experimental, hence the pin). If a newer OpenCode drops
    or renames a route this adapter calls, re-capture and this test names it.
    """
    spec = json.loads((_FIXTURES / "openapi_v2.json").read_text())
    used = {
        "/api/session": {"get", "post"},
        "/api/session/{sessionID}/prompt": {"post"},
        "/api/session/{sessionID}/interrupt": {"post"},
        "/api/session/{sessionID}/fork": {"post"},
        "/api/session/{sessionID}/agent": {"post"},
        "/api/session/{sessionID}/model": {"post"},
        "/api/session/{sessionID}/compact": {"post"},
        "/api/session/{sessionID}/message": {"get"},
        "/api/event": {"get"},
        "/api/info": {"get"},
    }

    assert spec["info"]["description"].startswith("Experimental")
    for path, methods in used.items():
        assert methods <= set(spec["paths"][path]), path


# --- issue #101: compact() ----------------------------------------------------------
#
# The compact response, an empty message list and the fork-of-empty error are real
# v2.1.4 captures (`compact_admitted.json`, `compaction_messages_empty.json`,
# `fork_empty_session.json`). The `running`/`completed`/`failed` compaction messages
# are built from the pinned OpenAPI schema (`Session.Message.Compaction.*`): a real
# compaction needs a model provider, which the capture host did not have.


def _compaction(message_id: str, status: str, **fields: Any) -> dict[str, Any]:
    return {
        "type": "compaction",
        "id": message_id,
        "status": status,
        "reason": "manual",
        "time": {"created": 1},
        **fields,
    }


class _CompactServer:
    """Answers `POST .../compact` with the real capture and each `GET .../message`
    with the next scripted body (the last one repeats).
    """

    def __init__(self, *polls: Any, compact_status: int = 200) -> None:
        self.polls = list(polls)
        self.compact_status = compact_status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "POST":
            if self.compact_status != 200:
                return httpx.Response(
                    self.compact_status, json={"_tag": "ConflictError"}
                )
            return httpx.Response(200, text=_fixture("compact_admitted.json"))
        body = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, json={"data": body, "cursor": {}})


def _compact_runner(
    tmp_path: Path, server: _CompactServer, **opencode_kwargs: Any
) -> OpencodeHttpRunner:
    return OpencodeHttpRunner(
        _settings(tmp_path, **opencode_kwargs),
        transport=httpx.MockTransport(server),
        password=lambda: "pw-test",
        compact_poll_seconds=0.001,
    )


async def test_compact_admits_then_waits_for_the_new_compaction_to_complete(
    tmp_path: Path,
) -> None:
    server = _CompactServer(
        [],  # before the request: no compaction yet
        [_compaction("msg_1", "running", summary="")],
        [_compaction("msg_1", "completed", summary="what happened today")],
    )

    outcome = await _compact_runner(tmp_path, server).compact("ses_1")

    assert outcome == CompactOutcome(True)
    assert [f"{r.method} {r.url.path}" for r in server.requests][:2] == [
        "GET /api/session/ses_1/message",
        "POST /api/session/ses_1/compact",
    ]
    assert json.loads(server.requests[1].content) == {}
    assert server.requests[0].url.params["type"] == "compaction"
    assert server.requests[0].url.params["order"] == "desc"
    assert server.requests[0].url.params["limit"] == "1"
    assert server.requests[0].headers["authorization"].startswith("Basic ")


async def test_an_older_completed_compaction_is_not_mistaken_for_the_new_one(
    tmp_path: Path,
) -> None:
    old = _compaction("msg_old", "completed", summary="yesterday")
    server = _CompactServer(
        [old],
        [old],  # admitted, but the new message has not appeared yet
        [_compaction("msg_new", "failed", error={"type": "x", "message": "no model"})],
    )

    outcome = await _compact_runner(tmp_path, server).compact("ses_1")

    assert outcome == CompactOutcome(False, "opencode compaction failed: no model")


async def test_a_failed_compaction_without_a_message_uses_the_error_type(
    tmp_path: Path,
) -> None:
    server = _CompactServer([], [_compaction("m", "failed", error={"type": "boom"})])

    outcome = await _compact_runner(tmp_path, server).compact("ses_1")

    assert outcome == CompactOutcome(False, "opencode compaction failed: boom")


async def test_a_failed_compaction_without_any_error_still_fails(
    tmp_path: Path,
) -> None:
    server = _CompactServer([], [_compaction("m", "failed")])

    outcome = await _compact_runner(tmp_path, server).compact("ses_1")

    assert outcome == CompactOutcome(False, "opencode compaction failed")


async def test_a_session_with_nothing_to_compact_times_out(tmp_path: Path) -> None:
    """The real server admits a compaction of an empty session and then produces no
    compaction message at all.
    """
    server = _CompactServer(_fixture("compaction_messages_empty.json"))

    outcome = await _compact_runner(tmp_path, server, run_timeout_seconds=0.05).compact(
        "ses_1"
    )

    assert outcome.compacted is False
    assert outcome.error is not None and "run_timeout_seconds=0.05" in outcome.error


async def test_a_refused_admission_is_a_failed_outcome_not_an_exception(
    tmp_path: Path,
) -> None:
    server = _CompactServer([], compact_status=409)

    outcome = await _compact_runner(tmp_path, server).compact("ses_1")

    assert outcome.compacted is False
    assert outcome.error is not None and "409" in outcome.error


async def test_an_unreachable_server_is_a_failed_outcome(tmp_path: Path) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    runner = OpencodeHttpRunner(
        _settings(tmp_path),
        transport=httpx.MockTransport(refuse),
        password=lambda: "pw-test",
    )

    assert await runner.compact("ses_1") == CompactOutcome(False, "refused")


async def test_a_non_object_message_listing_is_a_failed_outcome(
    tmp_path: Path,
) -> None:
    server = _CompactServer("[1, 2]")

    outcome = await _compact_runner(tmp_path, server).compact("ses_1")

    assert outcome.compacted is False
    assert outcome.error == "opencode server returned a non-object JSON body"


async def test_odd_message_listings_are_ignored_until_a_real_one_arrives(
    tmp_path: Path,
) -> None:
    server = _CompactServer(
        [],
        '{"data": "nope", "cursor": {}}',
        ["not an object"],
        [_compaction("m", "completed", summary="ok")],
    )

    assert await _compact_runner(tmp_path, server).compact("ses_1") == CompactOutcome(
        True
    )
