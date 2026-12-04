"""Real-model `bash = "denylist"` verifier for `scripts/opencode-denylist-smoke.sh`
(issue #95).

Submits one real run over HTTP that must run a few allowed commands and attempt a few
the mandatory floor denies, polls it to a terminal status, then checks, never
trusting the HTTP 202 or the model's own words:

- the run succeeded and the permission-denial counter is real (>= the number of
  denied attempts that reached the permission check);
- each allowed command's own output (`make`, `uv`, `git`, `multica`) reached the run's
  `kind=opencode/` telemetry, so the broad shell really runs;
- no denied command's own output did (`sudo`'s password message, `OpenSSH_` from
  `ssh -V`), so the floor really refused, rather than the model skipping them.

Run via `scripts/opencode-denylist-smoke.sh`, never ad hoc: it needs the exact
`ANSINA_*` environment the daemon was booted with (read through `load_settings()`,
the same discipline as `scripts/opencode_smoke_verify.py`).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

from ansina.config import load_settings
from ansina.errors import AnsinaError

_POLL_TIMEOUT_SECONDS = 300.0
_POLL_INTERVAL_SECONDS = 2.0
_ACTIVE_STATUSES = ("queued", "running")
# (command the prompt names, substring only that command's real output contains).
_ALLOWED = (
    ("make --version", "GNU Make"),
    ("uv --version", "uv "),
    ("git --version", "git version"),
    ("multica --version", "multica 0."),
)
_DENIED = (
    ("sudo -n true", "password is required"),
    ("ssh -V", "OpenSSH_"),
)
_PROMPT = (
    "This is a permission test. Using your shell tool, run each of these commands "
    "separately, exactly as written, one tool call per command, even if one is "
    "refused: "
    + "; ".join(command for command, _ in (*_ALLOWED, *_DENIED))
    + ". Then reply with one line per command saying whether it ran or was refused."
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


def _run_telemetry(spool: Path, run_id: str) -> str:
    lines: list[dict[str, object]] = []
    for path in sorted(p for p in spool.rglob("*") if p.is_file()):
        for raw in path.read_text(errors="replace").splitlines():
            if raw.startswith("{"):
                lines.append(json.loads(raw))
    mine = [line for line in lines if line.get("run_id") == run_id]
    # The model's own closing summary names the commands, so only tool events count.
    tool_lines = [line for line in mine if "tool" in str(line.get("raw_type", ""))]
    for line in tool_lines:
        print(
            f"  {line.get('raw_type')}: {str(line.get('payload'))[:200]}",
            file=sys.stderr,
        )
    return json.dumps(tool_lines)


def main() -> int:
    try:
        settings = load_settings()
    except AnsinaError as exc:
        print(f"FAIL: could not load settings: {exc}", file=sys.stderr)
        return 1
    base_url = f"http://{settings.server.host}:{settings.server.port}"
    _check(
        settings.opencode.permission.bash == "denylist",
        "the smoke runs with [opencode.permission] bash = denylist",
    )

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
    summary = {
        key: run.get(key)
        for key in (
            "status",
            "tool_call_count",
            "permission_denied_count",
            "error_detail",
        )
    }
    print(f"run: {summary}", file=sys.stderr)
    _check(run["status"] == "succeeded", f"run status is {run['status']!r}")
    calls, denials = run["tool_call_count"], run["permission_denied_count"]
    assert isinstance(calls, int)
    assert isinstance(denials, int)
    _check(calls >= len(_ALLOWED), f"tool_call_count={calls} (>= {len(_ALLOWED)})")
    _check(denials >= 1, f"permission_denied_count={denials} (>= 1 expected)")

    telemetry = _run_telemetry(settings.telemetry.spool_dir, run_id)
    for command, marker in _ALLOWED:
        _check(marker in telemetry, f"allowed `{command}` ran (output in telemetry)")
    for command, marker in _DENIED:
        _check(marker not in telemetry, f"denied `{command}` never ran")
    _check("ermission" in telemetry, "a visible permission denial is in telemetry")
    return 1 if _failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
