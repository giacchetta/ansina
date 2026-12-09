"""`OpencodeHttpRunner` — the second `AgentRunner` adapter: drives the supervised
`opencode serve` (`ansina.opencode.server`, issue #88) over HTTP + SSE instead of
spawning one `opencode run` child per call. See issue #89.

Behavior pinned against a real OpenCode v2.1.4 server (captures in
`tests/unit/opencode/fixtures/`; none of this was documented — the OpenAPI document
types the event payload as an opaque string):

- Everything is under `/api/...` behind HTTP basic auth (user `opencode`, the
  per-process password from `ansina.opencode.server.process_password`).
- `POST /api/session` creates a session (optional `model` ref / `agent`).
  `POST /api/session/{id}/prompt` **returns immediately** (200, an inbox item) — it
  does not wait for the turn — so completion is learned from the event stream.
- `GET /api/event` is **one global stream** for every session and every kind of
  server event: JSON in bare `data:` lines (no `event:` field, `: heartbeat`
  comments between). Its first event is `server.connected`; events that belong to a
  session carry `data.sessionID`, so the stream is filtered client-side. The runner
  therefore subscribes *before* it sends the prompt — nothing sent earlier could be
  replayed — and sends the prompt only once `server.connected` has arrived.
- A turn ends with exactly one of `session.execution.succeeded`,
  `session.execution.failed` (`data.error.{type,message}`) or
  `session.execution.interrupted` (`data.reason`).
- `POST /api/session/{id}/interrupt` -> `{"interrupted": true}` and the turn then ends
  with `session.execution.interrupted`; `false` when nothing was running.
- `POST /api/session/{id}/compact` (body `{}`) only *admits* a compaction: it returns
  at once with an inbox item (`{"data": {"id", "sessionID", "type": "compaction",
  ...}}`), so `compact()` below learns the result from the session's `compaction`
  messages (`GET /api/session/{id}/message?type=compaction&order=desc&limit=1`, whose
  `status` is `running`, then `completed` or `failed`). An empty session has nothing
  to compact and produces no such message. `POST .../fork` on an empty session is a
  400 (`empty_session`).

The invariant is the port's (see `ansina.opencode.runner`): once a run is under way
`run()` never raises — only `asyncio.CancelledError` escapes. A refused connection, a
non-2xx answer, a dropped stream, a timeout and the output cap all resolve into a
terminal `RunOutcome`. Timeout and cancellation interrupt the session first
(best effort) so the server is not left burning a model turn nobody is waiting for.

Every event of the run's session — known or not — goes through `parse_run_event`
(redaction + truncation) and the same lookup table the CLI path uses, with the raw
type kept (unclassified ones are `RunEventType.OTHER`); nothing is dropped. The
adapter never replies to a permission request itself: Ansina's deny-by-default
config is the policy.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from ansina.config.settings import Settings
from ansina.logging import get_logger
from ansina.opencode.admission import AdmissionGate, check_prompt_size
from ansina.opencode.events import (
    CompactOutcome,
    RunOutcome,
    RunRequest,
    RunStatus,
    parse_run_event,
)
from ansina.opencode.runner import OnEvent
from ansina.opencode.server import LOOPBACK_HOST, SERVER_USERNAME, process_password

logger = get_logger(__name__)

_CONNECTED = "server.connected"
_SUCCEEDED = "session.execution.succeeded"
_FAILED = "session.execution.failed"
_INTERRUPTED = "session.execution.interrupted"

# SSE has no inherent end, so there is no read timeout: the run's own deadline
# (`run_timeout_seconds`) bounds the whole exchange.
_HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=None, write=10.0, pool=5.0)

# How often `compact()` re-reads the session's newest compaction message.
_COMPACT_POLL_SECONDS = 1.0


class _RunFailedError(Exception):
    """An expected, already-explained reason a run cannot proceed; becomes a
    `FAILED` outcome carrying this message.
    """


@dataclass(slots=True)
class _Tally:
    session_id: str | None = None
    prompt_sent: bool = False
    emitted: int = 0
    skipped: int = 0
    output_bytes: int = 0


def _model_ref(model: str) -> dict[str, str]:
    """`"<providerID>/<modelID>"` -> the server's `Model.Ref`."""
    provider, separator, model_id = model.partition("/")
    if not separator or not provider or not model_id:
        raise _RunFailedError(
            f"model {model!r} is not of the form '<provider>/<model>'"
        )
    return {"providerID": provider, "id": model_id}


def _json_object(response: httpx.Response) -> dict[str, Any]:
    body = response.json()
    if not isinstance(body, dict):
        raise _RunFailedError("opencode server returned a non-object JSON body")
    return body


def _id_of(session: object) -> str:
    session_id = session.get("id") if isinstance(session, dict) else None
    if not isinstance(session_id, str) or not session_id:
        raise _RunFailedError("opencode server returned a session without an id")
    return session_id


def _session_id(response: httpx.Response) -> str:
    return _id_of(_json_object(response).get("data"))


def _execution_error(data: dict[str, Any]) -> str:
    error = data.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("type")
        if message:
            return f"opencode run failed: {message}"
    return "opencode run failed"


def _compaction_error(message: dict[str, Any]) -> str:
    error = message.get("error")
    if isinstance(error, dict):
        detail = error.get("message") or error.get("type")
        if detail:
            return f"opencode compaction failed: {detail}"
    return "opencode compaction failed"


class OpencodeHttpRunner:
    """One `AgentRunner` over `httpx` against the supervised server. Admission control
    is the shared `AdmissionGate`. `auto_approve` has no meaning here: Ansina never
    emits an `ask` rule, so there is nothing for the server to wait on.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        password: Callable[[], str] = process_password,
        clock: Callable[[], float] = time.monotonic,
        compact_poll_seconds: float = _COMPACT_POLL_SECONDS,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._password = password
        self._clock = clock
        self._compact_poll_seconds = compact_poll_seconds
        self._gate = AdmissionGate(settings.opencode)

    async def run(self, request: RunRequest, on_event: OnEvent) -> RunOutcome:
        check_prompt_size(request.prompt, self._settings.opencode)
        async with self._gate.slot():
            return await self._run_one(request, on_event)

    async def _run_one(self, request: RunRequest, on_event: OnEvent) -> RunOutcome:
        opencode = self._settings.opencode
        start = self._clock()
        tally = _Tally()
        async with httpx.AsyncClient(
            base_url=f"http://{LOOPBACK_HOST}:{opencode.server_port}",
            auth=httpx.BasicAuth(SERVER_USERNAME, self._password()),
            transport=self._transport,
            timeout=_HTTP_TIMEOUT,
        ) as client:
            try:
                async with asyncio.timeout(opencode.run_timeout_seconds):
                    return await self._drive(client, request, on_event, tally, start)
            except TimeoutError:
                await self._interrupt(client, tally.session_id)
                return self._outcome(
                    tally,
                    start,
                    RunStatus.TIMEOUT,
                    "run exceeded opencode.run_timeout_seconds="
                    f"{opencode.run_timeout_seconds}",
                )
            except asyncio.CancelledError:
                await self._interrupt(client, tally.session_id)
                raise
            except (httpx.HTTPError, OSError, ValueError, _RunFailedError) as exc:
                logger.warning("opencode http run failed", extra={"error": str(exc)})
                if tally.prompt_sent:
                    await self._interrupt(client, tally.session_id)
                return self._outcome(tally, start, RunStatus.FAILED, str(exc))

    async def compact(self, session_id: str) -> CompactOutcome:
        """Compacts `session_id` and waits for the compaction to finish, bounded by
        `run_timeout_seconds` (one model call, so the run's own deadline is the
        right order of magnitude). Never raises (only `CancelledError`). A cancelled
        wait leaves the server's compaction running; there is nothing to interrupt
        that a later turn would not simply wait behind.
        """
        opencode = self._settings.opencode
        async with httpx.AsyncClient(
            base_url=f"http://{LOOPBACK_HOST}:{opencode.server_port}",
            auth=httpx.BasicAuth(SERVER_USERNAME, self._password()),
            transport=self._transport,
            timeout=_HTTP_TIMEOUT,
        ) as client:
            try:
                async with asyncio.timeout(opencode.run_timeout_seconds):
                    return await self._compact(client, session_id)
            except TimeoutError:
                return CompactOutcome(
                    False,
                    "compaction did not finish within opencode.run_timeout_seconds="
                    f"{opencode.run_timeout_seconds}",
                )
            except (httpx.HTTPError, OSError, ValueError, _RunFailedError) as exc:
                logger.warning("opencode compaction failed", extra={"error": str(exc)})
                return CompactOutcome(False, str(exc))

    async def _compact(
        self, client: httpx.AsyncClient, session_id: str
    ) -> CompactOutcome:
        """Admit the compaction, then poll until a compaction message newer than the
        one that existed before it settles (`completed` / `failed`).
        """
        previous = await self._newest_compaction(client, session_id)
        admitted = await client.post(f"/api/session/{session_id}/compact", json={})
        admitted.raise_for_status()
        while True:
            newest = await self._newest_compaction(client, session_id)
            if newest is not None and newest.get("id") != (previous or {}).get("id"):
                status = newest.get("status")
                if status == "completed":
                    return CompactOutcome(True)
                if status == "failed":
                    return CompactOutcome(False, _compaction_error(newest))
            await asyncio.sleep(self._compact_poll_seconds)

    async def _newest_compaction(
        self, client: httpx.AsyncClient, session_id: str
    ) -> dict[str, Any] | None:
        response = await client.get(
            f"/api/session/{session_id}/message",
            params={"type": "compaction", "order": "desc", "limit": 1},
        )
        response.raise_for_status()
        messages = _json_object(response).get("data")
        if not isinstance(messages, list) or not messages:
            return None
        newest = messages[0]
        return newest if isinstance(newest, dict) else None

    def _outcome(
        self,
        tally: _Tally,
        start: float,
        status: RunStatus,
        error: str | None,
        *,
        truncated: bool = False,
    ) -> RunOutcome:
        return RunOutcome(
            status=status,
            exit_code=None,
            events_emitted=tally.emitted,
            events_skipped=tally.skipped,
            duration_seconds=self._clock() - start,
            truncated=truncated,
            error=error,
        )

    async def _drive(
        self,
        client: httpx.AsyncClient,
        request: RunRequest,
        on_event: OnEvent,
        tally: _Tally,
        start: float,
    ) -> RunOutcome:
        tally.session_id = await self._resolve_session(client, request)
        async with client.stream("GET", "/api/event") as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                outcome = await self._handle_line(
                    client, line, request, on_event, tally, start
                )
                if outcome is not None:
                    return outcome
        return self._outcome(
            tally,
            start,
            RunStatus.FAILED,
            "opencode event stream closed before the run finished",
        )

    async def _handle_line(
        self,
        client: httpx.AsyncClient,
        line: str,
        request: RunRequest,
        on_event: OnEvent,
        tally: _Tally,
        start: float,
    ) -> RunOutcome | None:
        """One SSE line. `None` keeps reading; an outcome ends the run."""
        if not line.startswith("data:"):
            return None  # blank separator, `: heartbeat` comment, or a field we ignore
        raw = line[len("data:") :].strip()
        parsed = _parse_object(raw)
        if parsed is None:
            tally.skipped += 1
            return None
        event_type = parsed.get("type")
        data = parsed.get("data")
        data = data if isinstance(data, dict) else {}

        if event_type == _CONNECTED and not tally.prompt_sent:
            # Subscribed: only now can no event of this turn be missed.
            await self._send_prompt(client, request, tally)
            return None
        if data.get("sessionID") != tally.session_id:
            return None  # another session's, or a server-wide, event

        opencode = self._settings.opencode
        tally.output_bytes += len(line.encode("utf-8"))
        if tally.output_bytes > opencode.max_run_output_bytes:
            await self._interrupt(client, tally.session_id)
            return self._outcome(
                tally,
                start,
                RunStatus.FAILED,
                "run output exceeded opencode.max_run_output_bytes="
                f"{opencode.max_run_output_bytes}",
                truncated=True,
            )
        event = parse_run_event(
            raw, max_event_bytes=opencode.max_event_bytes, sequence=tally.emitted
        )
        assert event is not None  # `_parse_object` already accepted this exact text
        tally.emitted += 1
        on_event(event)

        if event_type == _SUCCEEDED:
            return self._outcome(tally, start, RunStatus.COMPLETED, None)
        if event_type == _FAILED:
            return self._outcome(tally, start, RunStatus.FAILED, _execution_error(data))
        if event_type == _INTERRUPTED:
            return self._outcome(
                tally,
                start,
                RunStatus.FAILED,
                "opencode run was interrupted "
                f"(reason: {data.get('reason', 'unknown')})",
            )
        return None

    async def _resolve_session(
        self, client: httpx.AsyncClient, request: RunRequest
    ) -> str:
        """New session, or the requested one: `session_id`, `continue_last` (the
        newest session) and `fork` mirror the CLI's flags. The configured/requested
        model and agent are applied to whichever session results.
        """
        opencode = self._settings.opencode
        model = request.model if request.model is not None else opencode.model
        agent = request.agent if request.agent is not None else opencode.agent

        if request.session_id is None and not request.continue_last:
            body: dict[str, Any] = {}
            if model:
                body["model"] = _model_ref(model)
            if agent:
                body["agent"] = agent
            response = await client.post("/api/session", json=body)
            response.raise_for_status()
            return _session_id(response)

        if request.session_id is not None:
            session_id = request.session_id
        else:
            listing = await client.get("/api/session", params={"limit": 1})
            listing.raise_for_status()
            sessions = _json_object(listing).get("data")
            if not isinstance(sessions, list) or not sessions:
                raise _RunFailedError(
                    "continue_last: the server has no session to continue"
                )
            session_id = _id_of(sessions[0])
        if request.fork:
            forked = await client.post(f"/api/session/{session_id}/fork", json={})
            forked.raise_for_status()
            session_id = _session_id(forked)
        if agent:
            applied = await client.post(
                f"/api/session/{session_id}/agent", json={"agent": agent}
            )
            applied.raise_for_status()
        if model:
            applied = await client.post(
                f"/api/session/{session_id}/model", json={"model": _model_ref(model)}
            )
            applied.raise_for_status()
        return session_id

    async def _send_prompt(
        self, client: httpx.AsyncClient, request: RunRequest, tally: _Tally
    ) -> None:
        tally.prompt_sent = True
        response = await client.post(
            f"/api/session/{tally.session_id}/prompt", json={"text": request.prompt}
        )
        response.raise_for_status()

    async def _interrupt(
        self, client: httpx.AsyncClient, session_id: str | None
    ) -> None:
        """Best effort and bounded: aborting a turn nobody awaits any more must never
        hold up, or fail, the run that is already resolving.
        """
        if session_id is None:
            return
        try:
            await asyncio.wait_for(
                client.post(f"/api/session/{session_id}/interrupt"),
                timeout=self._settings.opencode.shutdown_timeout_seconds,
            )
        except (httpx.HTTPError, OSError, TimeoutError) as exc:
            logger.warning(
                "opencode http run: interrupt failed", extra={"error": str(exc)}
            )


def _parse_object(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None
