"""Zero-dependency HTTP server exposing `/tools`, `/tools/<tool_name>`, and `/reset`."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from app.errors import ToolError
from app.store import DataStore
from app.tools import ERROR_GUIDE, TOOL_HANDLERS, TOOL_SPECS, dispatch_tool


class AlcoviaHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], store: DataStore) -> None:
        self.store = store
        super().__init__(server_address, ToolRequestHandler)


class ToolRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr logging during clean automated test runs.
        return

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json_body(self) -> Any:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ToolError("invalid_request", "Missing Content-Length header.")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ToolError("invalid_request", "Invalid Content-Length header.") from exc
        if length <= 0:
            return {}
        raw_bytes = self.rfile.read(length)
        try:
            return json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ToolError("invalid_request", "Request body must be valid JSON.") from exc

    def do_GET(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/tools":
            self._send_json(
                HTTPStatus.OK,
                {"tools": TOOL_SPECS, "error_codes": ERROR_GUIDE},
            )
            return
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True})
            return
        self._send_json(
            HTTPStatus.NOT_FOUND,
            ToolError("not_found", f"Endpoint '{path}' not found.").to_dict(),
        )

    def do_POST(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        store: DataStore = self.server.store  # type: ignore[attr-defined]

        if path == "/reset":
            store.reset()
            self._send_json(HTTPStatus.OK, {"ok": True, "data": {"reset": True}})
            return

        if path.startswith("/tools/"):
            tool_name = path[len("/tools/") :]
            if "/" in tool_name or not tool_name:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    ToolError("not_found", f"Endpoint '{path}' not found.").to_dict(),
                )
                return
            if tool_name not in TOOL_HANDLERS:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    ToolError("not_found", f"Unknown tool '{tool_name}'.").to_dict(),
                )
                return
            try:
                payload = self._read_json_body()
            except ToolError as err:
                self._send_json(HTTPStatus.OK, err.to_dict())
                return
            result = dispatch_tool(store, tool_name, payload)
            self._send_json(HTTPStatus.OK, result)
            return

        self._send_json(
            HTTPStatus.NOT_FOUND,
            ToolError("not_found", f"Endpoint '{path}' not found.").to_dict(),
        )


def create_server(
    data_dir: str | Any,
    log_path: str | Any,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> AlcoviaHTTPServer:
    from pathlib import Path

    store = DataStore(Path(data_dir), Path(log_path))
    return AlcoviaHTTPServer((host, port), store)
