"""A minimal HTTP MCP server (plain JSON responses) for
`scripts/opencode-mcp-smoke.sh`: one tool, `hello`, answering with a fixed nonce.

Usage: `opencode_mcp_fake_http.py <port> <log-path>`. It answers 401 unless the
request carries `Authorization: Bearer $HTTP_MCP_TOKEN`, and appends one line per
request to the log (`<method> auth_ok=<bool>`, never a header value), so the
verifier can prove the header built from Ansina's `{env:...}` pass-through arrived
intact on the real `tools/call`.

Not part of the daemon: smoke-test scaffolding only, stdlib only.
"""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

NONCE = "HELLO-HTTP-4712"


def _result(method: str, params: dict[str, object]) -> dict[str, object]:
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "smoke-http", "version": "0"},
        }
    if method == "tools/list":
        return {
            "tools": [
                {
                    "name": "hello",
                    "description": "Returns a fixed token. Takes no arguments.",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
        }
    if method == "tools/call":
        return {"content": [{"type": "text", "text": NONCE}]}
    return {}


def _make_handler(expected: str, log_path: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            authorized = self.headers.get("authorization") == expected
            with open(log_path, "a", encoding="utf-8") as log:
                log.write(f"{body.get('method')} auth_ok={authorized}\n")
            if not authorized:
                self.send_response(401)
                self.end_headers()
                return
            message_id = body.get("id")
            if message_id is None:
                self.send_response(202)
                self.end_headers()
                return
            reply = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "result": _result(body.get("method", ""), body.get("params") or {}),
                }
            ).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def do_GET(self) -> None:
            self.send_response(405)
            self.end_headers()

    return Handler


def main() -> None:
    port, log_path = int(sys.argv[1]), sys.argv[2]
    expected = f"Bearer {os.environ['HTTP_MCP_TOKEN']}"
    HTTPServer(("127.0.0.1", port), _make_handler(expected, log_path)).serve_forever()


if __name__ == "__main__":
    main()
