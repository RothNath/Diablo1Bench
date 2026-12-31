"""Lightweight local HTTP+JSON bridge for Track A (Direct LLM Play).

Keeps a live `DirectPlayController` TCP connection to `IronmanEvaluatorProxy`
open across LLM turns so tool-calling LLMs, CLI clients (`dait llm-cmd`), and
external model runners can play BOTH `dait sim-server` AND live `DevilutionX`
through the exact same zero-heuristic HTTP+JSON interface.

Uses only Python stdlib (`asyncio`, `json`, `urllib`) — zero extra dependencies.
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from typing import Any

from dait.llm.controller import DirectPlayController


class DirectPlayHTTPBridge:
    """Minimal asyncio HTTP/1.1 JSON server fronting a live `DirectPlayController`."""

    def __init__(
        self,
        controller: DirectPlayController,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        backend_label: str = "simulator",
    ) -> None:
        self.controller = controller
        self.host = host
        self.port = int(port)
        self.backend_label = backend_label
        self.bound_port: int = self.port
        self._server: asyncio.AbstractServer | None = None
        self.shutdown_event = asyncio.Event()

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        socks = self._server.sockets
        if socks:
            self.bound_port = int(socks[0].getsockname()[1])
        return self.bound_port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: dict[str, Any],
    ) -> None:
        reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 500: "Internal Server Error"}.get(
            status, "OK"
        )
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(header + body)
        await writer.drain()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            req_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not req_line:
                return
            parts = req_line.decode("latin-1").strip().split(" ")
            if len(parts) < 2:
                await self._send_json(writer, 400, {"ok": False, "error": "Malformed HTTP request"})
                return
            method, path = parts[0].upper(), parts[1].split("?", 1)[0]

            content_length = 0
            while True:
                hline = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                if b":" in hline:
                    k, v = hline.decode("latin-1").split(":", 1)
                    if k.strip().lower() == "content-length":
                        content_length = int(v.strip() or "0")

            raw_body = b""
            if content_length > 0:
                raw_body = await asyncio.wait_for(reader.readexactly(content_length), timeout=10.0)

            if method == "GET" and path == "/health":
                await self._send_json(
                    writer,
                    200,
                    {
                        "ok": True,
                        "track": "llm",
                        "backend": self.backend_label,
                        "done": self.controller.done,
                        "turn": self.controller.turn,
                        "ticks": self.controller.ticks,
                        "clock": self.controller.get_clock(),
                    },
                )
                return

            if method == "GET" and path == "/state":
                obs = self.controller.get_observation()
                obs["track"] = "llm"
                obs["backend"] = self.backend_label
                await self._send_json(writer, 200, obs)
                return

            if method == "POST" and path == "/action":
                try:
                    data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                except json.JSONDecodeError as exc:
                    await self._send_json(writer, 400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                    return
                action = str(data.get("action", "")).strip()
                if not action and isinstance(data.get("actions"), list):
                    action = "batch"
                if not action:
                    await self._send_json(writer, 400, {"ok": False, "error": "Missing 'action' field"})
                    return
                params = data.get("params") if isinstance(data.get("params"), dict) else {
                    k: v for k, v in data.items() if k != "action"
                }
                try:
                    obs = await self.controller.execute_action(action, params)
                    obs["track"] = "llm"
                    obs["backend"] = self.backend_label
                    await self._send_json(writer, 200, obs)
                    if obs.get("done"):
                        self.shutdown_event.set()
                except Exception as exc:
                    await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return

            if method == "POST" and path == "/quit":
                obs = await self.controller.execute_action("quit", {})
                obs["track"] = "llm"
                obs["backend"] = self.backend_label
                await self._send_json(writer, 200, obs)
                self.shutdown_event.set()
                return

            await self._send_json(writer, 404, {"ok": False, "error": f"Unknown endpoint {method} {path}"})
        except Exception as exc:
            try:
                await self._send_json(writer, 500, {"ok": False, "error": str(exc)})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch_bridge_state(url: str = "http://127.0.0.1:8765", timeout: float = 30.0) -> dict[str, Any]:
    """Synchronously fetch the latest sanitized observation from a running `DirectPlayHTTPBridge`."""
    req = urllib.request.Request(f"{url.rstrip('/')}/state", method="GET")
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_bridge_action(
    action: str,
    params: dict[str, Any] | None = None,
    *,
    url: str = "http://127.0.0.1:8765",
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Synchronously send a primitive action to a running `DirectPlayHTTPBridge`."""
    payload = json.dumps({"action": action, "params": dict(params or {})}).encode("utf-8")
    req = urllib.request.Request(
        f"{url.rstrip('/')}/action",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {"ok": False, "error": f"HTTP {exc.code}: {body}"}
