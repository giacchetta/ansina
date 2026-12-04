"""A minimal stdio MCP server for `scripts/opencode-mcp-smoke.sh`: one tool, `ping`,
answering with a fixed nonce the verifier looks for in the run's telemetry.

At start-up it records, to `$PROBE_OUT`, the value of `MULTICA_SECRET` it received
and the names (never the values) of any `ANSINA_*` variables in its environment, so
the verifier can prove a credential reached the MCP child through Ansina's
`{env:...}` pass-through and that Ansina's own secrets did not.

Not part of the daemon: smoke-test scaffolding only, stdlib only.
"""

from __future__ import annotations

import json
import os
import sys

NONCE = "PONG-STDIO-4711"


def _record_probe() -> None:
    path = os.environ.get("PROBE_OUT")
    if not path:
        return
    ansina_names = sorted(name for name in os.environ if name.startswith("ANSINA_"))
    with open(path, "a", encoding="utf-8") as probe:
        probe.write(f"MULTICA_SECRET={os.environ.get('MULTICA_SECRET', '<unset>')}\n")
        probe.write(f"ANSINA_NAMES={','.join(ansina_names)}\n")


def _result(method: str, params: dict[str, object]) -> dict[str, object]:
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "smoke-stdio", "version": "0"},
        }
    if method == "tools/list":
        return {
            "tools": [
                {
                    "name": "ping",
                    "description": "Returns a fixed token. Takes no arguments.",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
        }
    if method == "tools/call":
        return {"content": [{"type": "text", "text": NONCE}]}
    return {}


def main() -> None:
    _record_probe()
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        message_id = message.get("id")
        if message_id is None:  # a notification: no reply
            continue
        reply = {
            "jsonrpc": "2.0",
            "id": message_id,
            "result": _result(message.get("method", ""), message.get("params") or {}),
        }
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
