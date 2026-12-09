"""Real GitHub MCP verifier for `scripts/opencode-github-mcp-smoke.sh` (issue #109).

Ansina has no GitHub-specific code: `[opencode.mcp.github]` is operator configuration
read from the host's own `ansina.toml`, the token comes only from the service's `.env`
through an `{env:VARNAME}` template. This verifier proves that configuration works
against the real server and a real token, never trusting an HTTP 202 or the model's
own words. Two modes, both run by the smoke script with the exact `ANSINA_*`
environment the daemon is booted with:

`preflight` (before anything boots, so a bad token never reaches an agent)
- `[opencode.mcp.github]` is configured, enabled, and names exactly one `{env:VAR}`;
- the token is not in the TOML text;
- the token can see **only** the repos in `ANSINA_SMOKE_GITHUB_ALLOWED_REPOS` (the
  repos OpenCode works on); a broader token is refused, naming nothing but a count;
- every denied repo (`ANSINA_SMOKE_GITHUB_DENIED_REPOS`) is private: a public repo is
  readable by every token, so it would prove nothing.

`run` (against the booted daemon)
- `GET /api/mcp` on the *supervised* server shows `github` `connected` (its
  per-process password is read from the child's own environment, same user/host);
- a real run calls the read-only `get_file_contents` on an allowed repo: it
  succeeded, counted the tool call, had zero permission denials, and an entry name
  GitHub itself lists for that repo reached the run's telemetry;
- the token appears in no telemetry file, daemon log or SQLite file of the run;
- over the configured server's own stdio, the same token reads the allowed repo and
  cannot read the denied one (a positive control, so a broken server cannot pass).

Never prints a token value or the name of a repo outside the allow-list.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from ansina.config import load_settings
from ansina.config.settings import OpencodeMcpServerSettings, Settings
from ansina.errors import AnsinaError

_SERVER_NAME = "github"
_GITHUB_API = "https://api.github.com"
_TOOL = "get_file_contents"
_PASSWORD_VARIABLE = "OPENCODE_SERVER_PASSWORD"
_ENV_REF = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
_POLL_TIMEOUT_SECONDS = 300.0
_POLL_INTERVAL_SECONDS = 2.0
_CONNECT_TIMEOUT_SECONDS = 60.0
_MCP_CALL_TIMEOUT_SECONDS = 60.0
_MAX_REPO_PAGES = 20
_ACTIVE_STATUSES = ("queued", "running")

_failures: list[str] = []


class SetupError(Exception):
    """The smoke cannot be run as configured (distinct from a failed check)."""


def _check(ok: bool, message: str) -> None:
    print(("PASS: " if ok else "FAIL: ") + message, file=sys.stderr)
    if not ok:
        _failures.append(message)


def _repos(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def _github_headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _configured_server(
    settings: Settings,
) -> tuple[OpencodeMcpServerSettings, str, str]:
    """The `github` server, its token variable's name and the token's value."""
    server = settings.opencode.mcp.get(_SERVER_NAME)
    if server is None or not server.enabled:
        raise SetupError(
            f"no enabled [opencode.mcp.{_SERVER_NAME}] in the base config "
            "(see ansina.example.toml)"
        )
    references = sorted(server.env_references)
    if len(references) != 1:
        raise SetupError(
            f"[opencode.mcp.{_SERVER_NAME}] must name exactly one {{env:VARNAME}} "
            f"credential, found {len(references)}"
        )
    token = os.environ.get(references[0], "")
    if not token:
        raise SetupError(f"{references[0]} is not set in the environment/.env")
    return server, references[0], token


def _token_scope_problem(token: str, allowed: set[str]) -> str | None:
    """`None` when every repo the token can list is in `allowed`."""
    seen: set[str] = set()
    for page in range(1, _MAX_REPO_PAGES + 1):
        response = httpx.get(
            f"{_GITHUB_API}/user/repos",
            params={"per_page": 100, "page": page},
            headers=_github_headers(token),
            timeout=30.0,
        )
        if response.status_code != 200:
            return f"could not list the token's repos (HTTP {response.status_code})"
        batch = response.json()
        if not batch:
            break
        seen.update(str(repo["full_name"]).lower() for repo in batch)
    else:
        return f"the token lists more than {_MAX_REPO_PAGES * 100} repos"
    extra = seen - allowed
    if extra:
        return (
            f"the token can access {len(extra)} repo(s) outside "
            "ANSINA_SMOKE_GITHUB_ALLOWED_REPOS (names withheld); use a token scoped "
            "to the repos OpenCode works on"
        )
    return None


def _preflight(settings: Settings) -> None:
    _, _, token = _configured_server(settings)
    config_file = Path(os.environ["ANSINA_CONFIG_FILE"])
    if config_file.is_file() and token in config_file.read_text(encoding="utf-8"):
        raise SetupError("the token value is in the TOML; it belongs in .env only")
    allowed = {repo.lower() for repo in _repos("ANSINA_SMOKE_GITHUB_ALLOWED_REPOS")}
    denied = [repo.lower() for repo in _repos("ANSINA_SMOKE_GITHUB_DENIED_REPOS")]
    if not allowed or not denied:
        raise SetupError(
            "set ANSINA_SMOKE_GITHUB_ALLOWED_REPOS and "
            "ANSINA_SMOKE_GITHUB_DENIED_REPOS (comma-separated owner/name; the "
            "denied ones private and not granted to the token) in the env file"
        )
    if allowed & set(denied):
        raise SetupError("a denied repo is also in the allowed list")
    problem = _token_scope_problem(token, allowed)
    if problem:
        raise SetupError(problem)
    for repo in denied:
        anonymous = httpx.get(
            f"{_GITHUB_API}/repos/{repo}", headers=_github_headers(), timeout=30.0
        )
        if anonymous.status_code == 200:
            raise SetupError(
                "a denied repo is public, so every token can read it; use private "
                "repos outside the token's grant"
            )
    print("preflight: PASS (token scope, denied repo, config)", file=sys.stderr)


def _server_password(port: int) -> str:
    """The supervised server's per-process password, from its own environment.

    The daemon generates it in memory and hands it only to the child, so this reads
    the child's environment (`ps eww`, same user, Linux and macOS).
    """
    table = subprocess.run(
        ["ps", "-eo", "pid=,args="], capture_output=True, text=True, check=False
    ).stdout
    pids = [
        line.split(None, 1)[0]
        for line in table.splitlines()
        if "opencode" in line and "serve" in line and f"--port {port}" in line
    ]
    for pid in pids:
        environment = subprocess.run(
            ["ps", "eww", "-p", pid, "-o", "command="],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        match = re.search(rf"{_PASSWORD_VARIABLE}=(\S+)", environment)
        if match:
            return match.group(1)
    raise SetupError(
        f"no supervised `opencode serve` on port {port} to authenticate to"
    )


def _github_mcp_status(port: int, password: str) -> str:
    response = httpx.get(
        f"http://127.0.0.1:{port}/api/mcp", auth=("opencode", password), timeout=10.0
    )
    if response.status_code != 200:
        return f"http {response.status_code}"
    for server in response.json().get("data", []):
        if server.get("name") == _SERVER_NAME:
            status = server.get("status")
            return str(status.get("status") if isinstance(status, dict) else status)
    return "absent"


def _check_connected(port: int) -> None:
    password = _server_password(port)
    deadline = time.monotonic() + _CONNECT_TIMEOUT_SECONDS
    status = _github_mcp_status(port, password)
    while status in ("pending", "absent") and time.monotonic() < deadline:
        time.sleep(1.0)
        status = _github_mcp_status(port, password)
    _check(status == "connected", f"GET /api/mcp: {_SERVER_NAME} is {status!r}")


def _spool_text(spool: Path) -> str:
    files = sorted(path for path in spool.rglob("*") if path.is_file())
    return "\n".join(path.read_text(errors="replace") for path in files)


def _poll(base_url: str, run_id: str) -> dict[str, object]:
    deadline = time.monotonic() + _POLL_TIMEOUT_SECONDS
    run: dict[str, object] = {}
    while time.monotonic() < deadline:
        run = httpx.get(f"{base_url}/opencode/runs/{run_id}", timeout=10.0).json()
        if run["status"] not in _ACTIVE_STATUSES:
            break
        time.sleep(_POLL_INTERVAL_SECONDS)
    return run


def _entry_names(token: str, repo: str) -> list[str]:
    response = httpx.get(
        f"{_GITHUB_API}/repos/{repo}/contents/",
        headers=_github_headers(token),
        timeout=30.0,
    )
    if response.status_code != 200:
        raise SetupError(f"could not list {repo}'s root (HTTP {response.status_code})")
    names = [str(entry["name"]) for entry in response.json()]
    if not names:
        raise SetupError(f"{repo} is empty; pick an allowed repo with files in it")
    return names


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
    tool_calls = run["tool_call_count"]
    assert isinstance(tool_calls, int)
    _check(tool_calls >= 1, f"tool_call_count={tool_calls} (>= 1 expected)")
    _check(
        run["permission_denied_count"] == 0,
        f"permission_denied_count={run['permission_denied_count']} (0 expected)",
    )


def _check_no_token_leak(token: str, spool: Path, scratch: Path) -> None:
    haystacks: dict[str, bytes] = {"telemetry": _spool_text(spool).encode()}
    log = scratch / "run.log"
    haystacks["daemon log"] = log.read_bytes() if log.exists() else b""
    for path in sorted(scratch.glob("ansina.db*")):
        haystacks[path.name] = path.read_bytes()
    for name, data in haystacks.items():
        _check(token.encode() not in data, f"the token is not in {name}")


def _mcp_session_env(
    server: OpencodeMcpServerSettings, scratch: Path
) -> dict[str, str]:
    """What OpenCode's child gets for this server: `PATH`, an isolated `HOME`, and
    `environment` with `{env:VARNAME}` resolved from this process's environment."""
    resolved = {
        key: _ENV_REF.sub(lambda match: os.environ.get(match.group(1), ""), value)
        for key, value in server.environment.items()
    }
    return {"PATH": os.environ.get("PATH", ""), "HOME": str(scratch), **resolved}


def _call_over_stdio(
    server: OpencodeMcpServerSettings, scratch: Path, repo: str
) -> bool:
    """`get_file_contents` on `repo` root through the configured server's own stdio.

    `True` when the server reported success, `False` on a JSON-RPC error or an
    `isError` result. Content is never printed.
    """
    owner, _, name = repo.partition("/")
    process = subprocess.Popen(
        list(server.command),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=_mcp_session_env(server, scratch),
    )
    timer = threading.Timer(_MCP_CALL_TIMEOUT_SECONDS, process.kill)
    timer.start()
    assert process.stdin is not None and process.stdout is not None

    def send(message: dict[str, object]) -> None:
        process.stdin.write(json.dumps(message) + "\n")  # type: ignore[union-attr]
        process.stdin.flush()  # type: ignore[union-attr]

    def reply(request_id: int) -> dict[str, object]:
        for line in process.stdout:  # type: ignore[union-attr]
            if line.startswith("{"):
                message = json.loads(line)
                if message.get("id") == request_id:
                    return message  # type: ignore[no-any-return]
        raise SetupError("the MCP server closed without answering")

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "ansina-smoke", "version": "0"},
                },
            }
        )
        reply(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": _TOOL,
                    "arguments": {"owner": owner, "repo": name, "path": "/"},
                },
            }
        )
        answer = reply(2)
    finally:
        timer.cancel()
        process.kill()
        process.wait()
    result = answer.get("result")
    return (
        "error" not in answer
        and isinstance(result, dict)
        and not result.get("isError", False)
    )


def _check_negative(server: OpencodeMcpServerSettings, scratch: Path) -> None:
    allowed = _repos("ANSINA_SMOKE_GITHUB_ALLOWED_REPOS")[0]
    _check(
        _call_over_stdio(server, scratch, allowed),
        "over the MCP server's stdio the token reads the allowed repo (control)",
    )
    for index, denied in enumerate(_repos("ANSINA_SMOKE_GITHUB_DENIED_REPOS"), 1):
        _check(
            not _call_over_stdio(server, scratch, denied),
            f"over the MCP server's stdio the token cannot read denied repo #{index}",
        )


def _run(settings: Settings) -> int:
    server, _, token = _configured_server(settings)
    base_url = f"http://{settings.server.host}:{settings.server.port}"
    scratch = Path(os.environ["ANSINA_SMOKE_SCRATCH"])
    repo = _repos("ANSINA_SMOKE_GITHUB_ALLOWED_REPOS")[0]
    names = _entry_names(token, repo)

    _check_connected(settings.opencode.server_port)

    prompt = (
        f"Call the tool named github_{_TOOL} with owner and repo for {repo} and "
        "path '/' to list the repository's root. Then reply with the names of the "
        "entries it returned, nothing else."
    )
    submit = httpx.post(
        f"{base_url}/opencode/runs", json={"prompt": prompt}, timeout=10.0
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
    _check(
        any(json.dumps(name)[1:-1] in run_telemetry for name in names),
        "an entry name GitHub lists for the repo reached the run's telemetry",
    )
    _check_no_token_leak(token, spool, scratch)
    _check_negative(server, scratch)
    return 1 if _failures else 0


def main(argv: list[str]) -> int:
    mode = argv[1] if len(argv) > 1 else "run"
    if mode not in ("preflight", "run"):
        print(
            "usage: opencode_github_mcp_smoke_verify.py [preflight|run]",
            file=sys.stderr,
        )
        return 2
    try:
        settings = load_settings()
    except AnsinaError as exc:
        print(f"FAIL: could not load settings: {exc}", file=sys.stderr)
        return 1
    try:
        if mode == "preflight":
            _preflight(settings)
            return 0
        return _run(settings)
    except SetupError as exc:
        print(f"SETUP: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
