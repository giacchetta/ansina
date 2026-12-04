"""Real-model `[opencode.mcp]` verifier for `scripts/opencode-mcp-smoke.sh`.

Submits one real run over HTTP that must call a tool of each fake MCP server
(`opencode_mcp_fake_stdio.py`, `opencode_mcp_fake_http.py`), polls it to a terminal
status, then checks, never trusting the HTTP 202 or the model's own words:

- the run succeeded, made tool calls, and was denied none;
- each server's nonce reached the run's `kind=opencode/` telemetry (the tool really
  ran), the HTTP server saw a `tools/call` with the right `Authorization` header
  and no unauthenticated request, the stdio server received its `environment`
  secret and no `ANSINA_*` variable;
- neither generated secret value appears in telemetry, the daemon log, or SQLite.

Run via `scripts/opencode-mcp-smoke.sh`, never ad hoc: it needs the exact `ANSINA_*`
environment the daemon was booted with (read through `load_settings()`, the same
discipline as `scripts/opencode_smoke_verify.py`). Never prints a secret value.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import httpx

from ansina.config import load_settings
from ansina.errors import AnsinaError

_POLL_TIMEOUT_SECONDS = 300.0
_POLL_INTERVAL_SECONDS = 2.0
_ACTIVE_STATUSES = ("queued", "running")
_STDIO_NONCE = "PONG-STDIO-4711"
_HTTP_NONCE = "HELLO-HTTP-4712"
_PROMPT = (
    "Call the tool named fakestdio_ping and the tool named fakehttp_hello (neither "
    "takes arguments). Then reply with the exact text each returned, nothing else."
)

_failures: list[str] = []


def _check(ok: bool, message: str) -> None:
    print(("PASS: " if ok else "FAIL: ") + message, file=sys.stderr)
    if not ok:
        _failures.append(message)


def _poll(base_url: str, run_id: str) -> dict[str, object]:
    deadline = time.monotonic() + _POLL_TIMEOUT_SECONDS
    run: dict[str, object] = {}
    while time.monotonic() < deadline:
        run = httpx.get(f"{base_url}/opencode/runs/{run_id}", timeout=10.0).json()
        if run["status"] not in _ACTIVE_STATUSES:
            break
        time.sleep(_POLL_INTERVAL_SECONDS)
    return run


def _spool_text(spool: Path) -> str:
    files = sorted(path for path in spool.rglob("*") if path.is_file())
    return "\n".join(path.read_text(errors="replace") for path in files)


def _check_run(run: dict[str, object]) -> None:
    summary = {
        key: run.get(key)
        for key in (
            "status",
            "tool_call_count",
            "permission_denied_count",
            "event_count",
            "error_detail",
        )
    }
    print(f"run: {summary}", file=sys.stderr)
    _check(run["status"] == "succeeded", f"run status is {run['status']!r}")
    # OpenCode v2 reaches MCP tools through Code Mode's `execute`, so both MCP calls
    # may be one tool call: at least one, never a denial.
    tool_calls = run["tool_call_count"]
    assert isinstance(tool_calls, int)
    _check(tool_calls >= 1, f"tool_call_count={tool_calls} (>= 1 expected)")
    _check(
        run["permission_denied_count"] == 0,
        f"permission_denied_count={run['permission_denied_count']} (0 expected)",
    )


def _check_servers(run_telemetry: str, scratch: Path) -> None:
    _check(_STDIO_NONCE in run_telemetry, "the stdio tool's result reached telemetry")
    _check(_HTTP_NONCE in run_telemetry, "the http tool's result reached telemetry")
    http_log = (scratch / "http.log").read_text(encoding="utf-8")
    print(f"http.log:\n{http_log}", file=sys.stderr)
    _check(
        "tools/call auth_ok=True" in http_log,
        "the remote server got tools/call with the right Authorization header",
    )
    _check("auth_ok=False" not in http_log, "no unauthenticated request reached it")
    probe = (scratch / "probe.txt").read_text(encoding="utf-8").splitlines()
    secret = os.environ["MULTICA_SECRET"]
    _check(
        f"MULTICA_SECRET={secret}" in probe,
        "the stdio server received its environment secret",
    )
    ansina_lines = [line for line in probe if line.startswith("ANSINA_NAMES=")]
    _check(
        ansina_lines == ["ANSINA_NAMES="],
        "no ANSINA_* variable reached the MCP child",
    )


def _check_no_secret_leaks(spool: Path, scratch: Path) -> None:
    secrets = [os.environ["MULTICA_SECRET"], os.environ["HTTP_MCP_TOKEN"]]
    haystacks: dict[str, bytes] = {"telemetry": _spool_text(spool).encode()}
    log = scratch / "run.log"
    haystacks["daemon log"] = log.read_bytes() if log.exists() else b""
    for path in sorted(scratch.glob("ansina.db*")):
        haystacks[path.name] = path.read_bytes()
    for name, data in haystacks.items():
        leaked = any(secret.encode() in data for secret in secrets)
        _check(not leaked, f"no MCP secret value in {name}")


def main() -> int:
    try:
        settings = load_settings()
    except AnsinaError as exc:
        print(f"FAIL: could not load settings: {exc}", file=sys.stderr)
        return 1
    base_url = f"http://{settings.server.host}:{settings.server.port}"
    scratch = Path(os.environ["ANSINA_SMOKE_SCRATCH"])

    ready = httpx.get(f"{base_url}/readyz", timeout=10.0)
    print(f"readyz: {ready.status_code} {ready.text[:300]}", file=sys.stderr)
    submit = httpx.post(
        f"{base_url}/opencode/runs", json={"prompt": _PROMPT}, timeout=10.0
    )
    if submit.status_code != 202:
        print(
            f"FAIL: POST /opencode/runs returned {submit.status_code}: {submit.text}",
            file=sys.stderr,
        )
        return 1
    run_id = submit.json()["id"]
    print(f"Submitted run {run_id!r}", file=sys.stderr)

    run = _poll(base_url, run_id)
    _check_run(run)
    spool = settings.telemetry.spool_dir
    lines = [
        json.loads(line)
        for line in _spool_text(spool).splitlines()
        if line.startswith("{")
    ]
    run_telemetry = json.dumps([line for line in lines if line.get("run_id") == run_id])
    _check_servers(run_telemetry, scratch)
    _check_no_secret_leaks(spool, scratch)
    return 1 if _failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
