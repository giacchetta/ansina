#!/usr/bin/env python3
"""A fake `opencode` binary — an executable Python stub standing in for the real
OpenCode CLI in `tests/e2e/test_server.py`'s own fake-executor test (issue #77).

Neither CI leg installs the real `opencode` binary (see `docs/opencode.md`), so
this is what lets the e2e suite exercise a real subprocess spawn, a real
`--version`/`debug config` preflight pass, and a real line-delimited JSON event
stream — with **zero production-code special-casing**: `ansina.opencode.preflight`/
`ansina.opencode.runner.OpencodeCliRunner` never know they're talking to this
script rather than the real binary. Its directory is prepended to `PATH` by the
test that uses it, the same way a real `opencode` install would be resolved via
`shutil.which`.

Answers exactly the four invocation shapes `ansina.opencode` actually makes:

- `--version` -> a fixed version string on stdout, matching the prefix the test
  configures `[opencode] required_version_prefix` to.
- `debug config` -> the real v2 shape: a list of config-source documents, one of
  which carries `info.permissions` as an ordered `{action, resource, effect}`
  rule list translated from the `OPENCODE_CONFIG_CONTENT` the child was given
  (`bash` -> `shell`), so the preflight's effective-permission check really
  runs and finds exactly what Ansina configured.
- `run <prompt> [flags...]` -> a short, canned sequence of line-delimited JSON
  events on stdout, then exits 0 — real output a real `OpencodeCliRunner.run()`
  parses through `ansina.opencode.events.parse_run_event` exactly as it would the
  real binary's.
- `serve --hostname <h> --port <p>` -> a tiny HTTP server on that address, with
  the real server's basic-auth + `GET /api/info` behavior, until SIGTERM/SIGINT,
  then exits 0 (issue #88's supervised server). It appends one JSON line (`pid`,
  `has_password`, the `OPENCODE_CONFIG_CONTENT` it was spawned with) to
  `$FAKE_OPENCODE_SERVE_LOG` when set, so a test can prove which config the
  long-lived server really got and kill it by pid. It also speaks the session
  routes `OpencodeHttpRunner` uses (issue #89), with the framing recorded from a
  real v2.1.4 server: `POST /api/session`, `POST /api/session/{id}/prompt` (returns
  at once), one global SSE `GET /api/event` opening with `server.connected`, and
  `POST /api/session/{id}/interrupt`. A prompt produces a short canned turn ending
  in `session.execution.succeeded`.

The `run` branch validates its own flags against an allow-list of what the real
v2 CLI actually accepts (`--format`/`--session`/`--model`/`--agent`/`--continue`/
`-c`/`--fork`/`--auto`) and rejects anything else the same way the real binary
does — `ERROR: Unrecognized flag: <flag> in command opencode run`, exit 1. This
is issue #81's own CI-level guard: `OpencodeCliRunner._build_argv()` passed a
`--dir` flag that does not exist on the real binary for two issues straight
(#75, #79's `RETRY`/`NUDGE`) before a human caught it with a real install, in
part because this fake used to accept any flag at all. Rejecting unknown flags
here means the next argv regression fails on both CI legs, not only on real
hardware.

Not `pytest`-collected (no `test_*`/`*_test` name) — but, unlike `scripts/*.py`
(outside `src`/`tests`, so outside mypy's own `files` setting), it *is* under
`tests/`, so `mypy --strict` does check it; kept clean rather than excluded.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import signal
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_VERSION = "opencode v2.0.0-fake"

_CANNED_EVENTS = (
    {"type": "message", "role": "assistant", "text": "Hello from the fake."},
    {"type": "tool_call", "tool": "bash", "command": "echo hi"},
)

# What the real `opencode run` subcommand actually accepts, per issue #81's own
# flag audit against a real v2.1.4 binary's `--help` output — `--dir` is
# deliberately absent; it does not exist on the real CLI.
_RUN_FLAGS_WITH_VALUE = ("--format", "--session", "--model", "-m", "--agent")
_RUN_FLAGS_BARE = ("--continue", "-c", "--fork", "--auto")


def _run_argv_is_valid(run_args: list[str]) -> str | None:
    """Walks the arguments after `run`, mirroring the real CLI's own parser:
    the first non-flag element is the prompt, a bare flag consumes itself, a
    value flag consumes the next element too. Returns the first unrecognized
    flag, or `None` if every element was accounted for.
    """
    i = 0
    seen_prompt = False
    while i < len(run_args):
        arg = run_args[i]
        if arg in _RUN_FLAGS_WITH_VALUE:
            i += 2
        elif arg in _RUN_FLAGS_BARE:
            i += 1
        elif arg.startswith("-"):
            return arg
        elif not seen_prompt:
            seen_prompt = True
            i += 1
        else:
            return arg
    return None


_SERVE_FLAGS_WITH_VALUE = ("--hostname", "--port")


def _serve_args(serve_args: list[str]) -> tuple[str, int] | str:
    """`(hostname, port)` from the arguments after `serve`, or an error message —
    mirroring the real CLI by rejecting any flag it does not have.
    """
    values: dict[str, str] = {}
    i = 0
    while i < len(serve_args):
        flag = serve_args[i]
        if flag not in _SERVE_FLAGS_WITH_VALUE or i + 1 >= len(serve_args):
            return f"Unrecognized flag: {flag} in command opencode serve"
        values[flag] = serve_args[i + 1]
        i += 2
    if "--port" not in values:
        return "Missing --port in command opencode serve"
    return values.get("--hostname", "127.0.0.1"), int(values["--port"])


_SUBSCRIBERS: list[queue.Queue[dict[str, Any]]] = []
_SUBSCRIBERS_LOCK = threading.Lock()


def _broadcast(event: dict[str, Any]) -> None:
    with _SUBSCRIBERS_LOCK:
        for subscriber in _SUBSCRIBERS:
            subscriber.put(event)


def _session_event(event_type: str, session_id: str, **data: Any) -> dict[str, Any]:
    return {"type": event_type, "data": {"sessionID": session_id, **data}}


def _canned_turn(session_id: str) -> None:
    """What a prompt makes the fake server emit — the same shape and order the real
    server produced (`tests/unit/opencode/fixtures/sse_succeeded.txt`), minus the
    parts nothing asserts on.
    """
    time.sleep(0.1)  # the prompt response is already on the wire, like the real one
    _broadcast(_session_event("session.execution.started", session_id))
    _broadcast(_session_event("session.text.delta", session_id))
    _broadcast(_session_event("session.text.ended", session_id, text="Hi!"))
    _broadcast(_session_event("session.execution.succeeded", session_id))


class _ServeHandler(BaseHTTPRequestHandler):
    """Mirrors what the real v2 server does that Ansina relies on: `/api/*` is
    behind HTTP basic auth (username `opencode`, password from
    `OPENCODE_SERVER_PASSWORD`), `GET /api/info` answers 200 JSON when authorized
    and 401 JSON otherwise. Measured against a real v2.1.4 binary.
    """

    def _authorized(self) -> bool:
        expected = (
            "Basic "
            + base64.b64encode(
                f"opencode:{os.environ.get('OPENCODE_SERVER_PASSWORD', '')}".encode()
            ).decode()
        )
        return self.headers.get("Authorization") == expected

    def _reply(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        assert isinstance(body, dict)
        return body

    def do_GET(self) -> None:
        if not self._authorized():
            self._reply(401, {"_tag": "UnauthorizedError"})
        elif self.path == "/api/info":
            self._reply(200, {"version": "2.0.0-fake", "pid": os.getpid()})
        elif self.path == "/api/event":
            self._stream_events()
        else:
            self._reply(404, {"_tag": "NotFound"})

    def do_POST(self) -> None:
        if not self._authorized():
            self._reply(401, {"_tag": "UnauthorizedError"})
            return
        body = self._read_json()
        parts = self.path.strip("/").split("/")  # api / session / <id> / <verb>
        if self.path == "/api/session":
            self._reply(200, {"data": {"id": f"ses_fake_{int(time.time() * 1000)}"}})
        elif len(parts) == 4 and parts[:2] == ["api", "session"]:
            session_id, verb = parts[2], parts[3]
            if verb == "prompt":
                self._reply(200, {"data": {"sessionID": session_id, **body}})
                threading.Thread(target=_canned_turn, args=(session_id,)).start()
            elif verb == "interrupt":
                self._reply(200, {"interrupted": False})
            else:
                self._reply(404, {"_tag": "NotFound"})
        else:
            self._reply(404, {"_tag": "NotFound"})

    def _stream_events(self) -> None:
        """One global SSE stream: `data:` lines only, `server.connected` first."""
        subscriber: queue.Queue[dict[str, Any]] = queue.Queue()
        with _SUBSCRIBERS_LOCK:
            _SUBSCRIBERS.append(subscriber)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"type":"server.connected","data":{}}\n\n')
            self.wfile.flush()
            while True:
                try:
                    event = subscriber.get(timeout=0.5)
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
        except OSError:
            return  # the client went away
        finally:
            with _SUBSCRIBERS_LOCK:
                _SUBSCRIBERS.remove(subscriber)

    def log_message(self, format: str, *args: object) -> None:
        return


class _NoDnsServer(ThreadingHTTPServer):
    """`HTTPServer.server_bind()` calls `socket.getfqdn(host)`, a reverse-DNS lookup
    that can stall for many seconds on macOS CI runners — long enough to hold up the
    daemon's startup, which waits on this server's readiness. Skip it.
    """

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def _serve(hostname: str, port: int) -> int:
    log_path = os.environ.get("FAKE_OPENCODE_SERVE_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as log:
            config = json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT", "{}"))
            record = {
                "pid": os.getpid(),
                "config": config,
                "has_password": bool(os.environ.get("OPENCODE_SERVER_PASSWORD")),
            }
            log.write(json.dumps(record) + "\n")
    httpd = _NoDnsServer((hostname, port), _ServeHandler)
    # `shutdown()` blocks until `serve_forever()` returns, so it must not run in
    # the signal handler on the serving thread.
    stop = lambda _signum, _frame: threading.Thread(target=httpd.shutdown).start()  # noqa: E731
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"server listening on http://{hostname}:{port}", flush=True)
    httpd.serve_forever()
    httpd.server_close()
    return 0


def _debug_config() -> list[dict[str, Any]]:
    content = json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT", "{}"))
    rules: list[dict[str, str]] = []
    for key, value in content.get("permission", {}).items():
        action = "shell" if key == "bash" else key
        pairs = value.items() if isinstance(value, dict) else [("*", value)]
        rules.extend(
            {"action": action, "resource": resource, "effect": effect}
            for resource, effect in pairs
        )
    return [{"type": "document", "info": {"permissions": rules}}]


def main(argv: list[str]) -> int:
    if "--version" in argv:
        print(_VERSION)
        return 0

    if len(argv) >= 2 and argv[0] == "debug" and argv[1] == "config":
        print(json.dumps(_debug_config()))
        return 0

    if argv and argv[0] == "run":
        bad_flag = _run_argv_is_valid(argv[1:])
        if bad_flag is not None:
            print(
                f"ERROR\n  Unrecognized flag: {bad_flag} in command opencode run",
                file=sys.stderr,
            )
            return 1
        for event in _CANNED_EVENTS:
            print(json.dumps(event), flush=True)
        return 0

    if argv and argv[0] == "serve":
        parsed = _serve_args(argv[1:])
        if isinstance(parsed, str):
            print(f"ERROR\n  {parsed}", file=sys.stderr)
            return 1
        return _serve(*parsed)

    print(f"fake_opencode.py: unrecognized argv {argv!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
