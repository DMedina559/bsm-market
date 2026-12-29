"""Hardened on-demand NetherNet TCP signaling listener for Bedrock Server Manager.

BDS owns its configured server-port while running. When stopped, this plugin binds
that same port, answers cached discovery GETs, and wakes BDS on SDP POST.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import socket
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from bedrock_server_manager import (
    ExistingServerName,
    OperationActivityQuery,
    OperationName,
    PluginBase,
    app_event,
    data_provider,
    diagnostic_provider,
    task_loop,
)
from bedrock_server_manager.diagnostics.models import PluginValues

# Internal cadence constants
REFRESH_INTERVAL: float = 30.0
POLL_CADENCE_SECONDS: int = 5
WAKE_POLL_INTERVAL: float = 0.2
POST_FORWARD_ATTEMPTS: int = 3
POST_FORWARD_RETRY_DELAY: float = 0.35
DISCOVERY_CACHE_FILE: str = "discovery_cache.json"


class PluginSettings(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    servers: list[ExistingServerName] = Field(
        default_factory=list,
        description="Servers subject to NetherNet hibernation. Select servers to enable hibernation.",
    )
    public_host: str = Field(
        default="0.0.0.0",
        description="Default bind address for sleeping listeners (use 0.0.0.0 for LAN/WAN access).",
    )
    idle_seconds: int = Field(
        default=300,
        ge=30,
        le=86400,
        description="Seconds of zero players before hibernation.",
    )
    startup_timeout: int = Field(
        default=90,
        ge=10,
        le=300,
        description="Maximum seconds to wait for BSM RUNNING status and BDS signaling readiness after pre-start hooks complete.",
    )


class ServerSettings(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    public_host: str | None = Field(
        default=None,
        description="Override sleeping listener bind address for this server (defaults to server.properties server-ip or global public_host).",
    )
    idle_seconds: int | None = Field(
        default=None,
        ge=30,
        le=86400,
        description="Override idle seconds before hibernation for this server.",
    )
    startup_timeout: int | None = Field(
        default=None,
        ge=10,
        le=300,
        description="Override the timeout for BSM RUNNING status and BDS signaling readiness after pre-start hooks complete.",
    )


RuntimeState = Literal[
    "UNKNOWN",
    "UNCACHED",
    "SLEEPING",
    "STARTING",
    "WAKING",
    "RUNNING",
    "STOPPING",
    "PORT_BUSY",
    "ERROR",
]


@dataclass
class RuntimeConfig:
    """Resolved desired configuration for a server."""

    desired_host: str
    backend_host: str
    idle_seconds: int
    startup_timeout: int


@dataclass
class RuntimeStats:
    """Operational history, metrics, and error diagnostics."""

    last_wake_at: float | None = None
    last_wake_duration: float | None = None
    last_error: str | None = None
    last_refresh: float = 0.0
    total_wakes: int = 0
    total_idle_stops: int = 0


@dataclass
class Runtime:
    name: str
    config: RuntimeConfig
    stats: RuntimeStats = field(default_factory=RuntimeStats)

    # Desired port from server.properties
    desired_port: int | None = None

    # Observed network and listener state
    bound_host: str | None = None
    bound_port: int | None = None
    listener: asyncio.Server | None = None
    port_released_for_start: bool = False

    # Observed server and game state
    state: RuntimeState = "UNKNOWN"
    metadata: dict[str, Any] | None = None
    cached_body: bytes | None = None
    cached_response: bytes | None = None
    idle_since: float | None = None
    player_count: int = 0

    # Concurrency control
    wake_task: asyncio.Task | None = None
    start_task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    reconcile_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


REQUIRED_METADATA = {
    "name",
    "protocol",
    "version",
    "level",
    "players",
    "maxPlayers",
    "gameType",
}


class NetherNetHibernation(PluginBase):
    name = "NetherNet Hibernation"
    version = "1.2.0"
    plugin_api_version = ">=1.0,<2.0"
    author = "dmedina559"
    description = (
        "Zero-player BDS hibernation with instant NetherNet discovery response "
        "and seamless on-demand wake on Minecraft join."
    )
    settings_model = PluginSettings
    server_settings_model = ServerSettings
    permissions = [
        "servers:lifecycle",
        "servers:read",
        "properties:read",
        "diagnostics:read",
    ]

    @app_event("on_load")
    async def on_load(self, **kwargs):
        self._runtimes: dict[str, Runtime] = {}
        self._closed = False
        self._event_tasks: set[asyncio.Task] = set()
        self._cache_lock = asyncio.Lock()
        self._poll_lock = asyncio.Lock()
        self._persisted_cache: dict[str, bytes] = {}
        await self._load_persisted_cache()

    # -------------------------------------------------------------------------
    # Discovery Cache Persistence
    # -------------------------------------------------------------------------

    @staticmethod
    def _build_http_json_response(body: bytes) -> bytes:
        return (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n".encode("latin-1")
            + b"Connection: close\r\n\r\n"
            + body
        )

    async def _load_persisted_cache(self) -> None:
        try:
            raw = await self.api.runtime.read_plugin_file(
                DISCOVERY_CACHE_FILE,
                scope="private",
                format="json",
            )
            if not isinstance(raw, dict):
                return
            for server_name, payload in raw.items():
                if not isinstance(server_name, str) or not isinstance(payload, str):
                    continue
                body = payload.encode("utf-8")
                try:
                    self._validated_metadata(json.loads(body))
                    self._persisted_cache[server_name] = body
                except (ValueError, json.JSONDecodeError):
                    self.logger.debug("Ignoring invalid persisted cache for %s", server_name)
        except FileNotFoundError:
            return
        except Exception as exc:
            self.logger.warning("Could not load persisted discovery cache: %s", exc)

    async def _save_persisted_cache(self, server_name: str, cached_body: bytes) -> None:
        async with self._cache_lock:
            if self._persisted_cache.get(server_name) == cached_body:
                return
            self._persisted_cache[server_name] = cached_body
            serialized = {
                name: body.decode("utf-8")
                for name, body in self._persisted_cache.items()
            }
            try:
                await self.api.runtime.write_plugin_file(
                    DISCOVERY_CACHE_FILE,
                    serialized,
                    scope="private",
                    format="json",
                )
            except Exception as exc:
                self.logger.warning(
                    "Could not persist discovery cache for %s: %s", server_name, exc
                )

    def _hydrate_runtime_cache(self, rt: Runtime) -> None:
        cached_body = self._persisted_cache.get(rt.name)
        if not cached_body or rt.cached_response is not None:
            return
        try:
            rt.metadata = self._validated_metadata(json.loads(cached_body))
            rt.cached_body = cached_body
            rt.cached_response = self._build_http_json_response(cached_body)
        except (ValueError, json.JSONDecodeError):
            self._persisted_cache.pop(rt.name, None)

    # -------------------------------------------------------------------------
    # Diagnostics & Telemetry
    # -------------------------------------------------------------------------

    @diagnostic_provider("hibernation")
    async def report_diagnostics(self) -> PluginValues:
        """Report server counts and health status to BSM's central health monitor."""
        sleeping = sum(1 for rt in self._runtimes.values() if rt.state == "SLEEPING")
        running = sum(1 for rt in self._runtimes.values() if rt.state == "RUNNING")
        waking = sum(1 for rt in self._runtimes.values() if rt.state == "WAKING")
        starting = sum(1 for rt in self._runtimes.values() if rt.state == "STARTING")
        stopping = sum(1 for rt in self._runtimes.values() if rt.state == "STOPPING")
        uncached = sum(1 for rt in self._runtimes.values() if rt.state == "UNCACHED")
        port_busy = sum(1 for rt in self._runtimes.values() if rt.state == "PORT_BUSY")
        errors = sum(1 for rt in self._runtimes.values() if rt.state == "ERROR")
        healthy_listeners = sum(
            1 for rt in self._runtimes.values() if rt.listener and rt.listener.is_serving()
        )
        total_configured = len(self._runtimes)

        total_wakes = sum(rt.stats.total_wakes for rt in self._runtimes.values())
        total_stops = sum(rt.stats.total_idle_stops for rt in self._runtimes.values())

        recent_wakes = [
            (rt.stats.last_wake_at, rt.stats.last_wake_duration)
            for rt in self._runtimes.values()
            if rt.stats.last_wake_at is not None and rt.stats.last_wake_duration is not None
        ]
        latest_wake = max(recent_wakes, key=lambda x: x[0])[1] if recent_wakes else None

        if port_busy > 0 or errors > 0:
            health_status: Literal["ok", "degraded", "unknown"] = "degraded"
        else:
            health_status = "ok"

        values: dict[str, float | bool | None] = {
            "configured_servers": float(total_configured),
            "sleeping_servers": float(sleeping),
            "running_servers": float(running),
            "waking_servers": float(waking),
            "starting_servers": float(starting),
            "stopping_servers": float(stopping),
            "uncached_servers": float(uncached),
            "port_busy_servers": float(port_busy),
            "error_servers": float(errors),
            "healthy_listeners": float(healthy_listeners),
            "total_wakes": float(total_wakes),
            "total_idle_stops": float(total_stops),
        }
        units: dict[str, Literal["count", "seconds", "milliseconds", "bytes", "percent"]] = {
            "configured_servers": "count",
            "sleeping_servers": "count",
            "running_servers": "count",
            "waking_servers": "count",
            "starting_servers": "count",
            "stopping_servers": "count",
            "uncached_servers": "count",
            "port_busy_servers": "count",
            "error_servers": "count",
            "healthy_listeners": "count",
            "total_wakes": "count",
            "total_idle_stops": "count",
        }

        if latest_wake is not None:
            values["last_wake_duration_seconds"] = round(latest_wake, 2)
            units["last_wake_duration_seconds"] = "seconds"

        return PluginValues(
            health=health_status,
            values=values,
            units=units,
        )

    @data_provider("nethernet_hibernation")
    async def stream_hibernation_status(self) -> dict[str, Any]:
        """Expose detailed JSON state for live UI inspection and debugging."""
        now = time.monotonic()
        return {
            "timestamp": time.time(),
            "servers": {
                name: {
                    "state": rt.state,
                    "desired_port": rt.desired_port,
                    "bound_address": f"{rt.bound_host}:{rt.bound_port}" if rt.bound_port else None,
                    "backend_target": (
                        f"{rt.config.backend_host}:{rt.desired_port}"
                        if rt.desired_port
                        else None
                    ),
                    "player_count": rt.player_count,
                    "idle_seconds_elapsed": round(now - rt.idle_since, 1) if rt.idle_since else None,
                    "idle_timeout": rt.config.idle_seconds,
                    "startup_timeout": rt.config.startup_timeout,
                    "has_cached_metadata": rt.metadata is not None,
                    "port_released_for_start": rt.port_released_for_start,
                    "last_wake_at": rt.stats.last_wake_at,
                    "last_wake_duration_seconds": (
                        round(rt.stats.last_wake_duration, 2)
                        if rt.stats.last_wake_duration
                        else None
                    ),
                    "last_refresh_elapsed": (
                        round(now - rt.stats.last_refresh, 1)
                        if rt.stats.last_refresh
                        else None
                    ),
                    "last_error": rt.stats.last_error,
                    "total_wakes": rt.stats.total_wakes,
                    "total_idle_stops": rt.stats.total_idle_stops,
                }
                for name, rt in self._runtimes.items()
            },
        }

    # -------------------------------------------------------------------------
    # Internal Helpers & Target Resolution
    # -------------------------------------------------------------------------

    async def _settings(self) -> PluginSettings:
        return PluginSettings.model_validate(await self.get_plugin_settings())

    async def _server_settings(self, name: str) -> ServerSettings:
        return ServerSettings.model_validate(
            await self.get_plugin_settings(scope="server", server_name=name)
        )

    async def _resolve_network_targets(
        self,
        rt: Runtime,
        settings: PluginSettings,
        server_cfg: ServerSettings,
    ) -> tuple[int, str, str]:
        """Resolve port, public bind host, and local backend dial host."""
        response = await self.api.properties.get_properties(request={"server_name": rt.name})
        if response.status != "success":
            raise ValueError(f"Cannot read server.properties for {rt.name}")

        port = int(response.properties["server-port"])
        if not 1 <= port <= 65535:
            raise ValueError(f"Invalid server-port {port} for {rt.name}")

        prop_ip = response.properties.get("server-ip", "").strip() or None
        desired_host = server_cfg.public_host or prop_ip or settings.public_host

        if prop_ip and prop_ip not in ("0.0.0.0", "::"):
            backend_host = prop_ip
        else:
            backend_host = "127.0.0.1"

        return port, desired_host, backend_host

    async def _summary(self, rt: Runtime):
        return (await self.api.server.get_summary(request={"server_name": rt.name})).summary

    async def _query_active_operations(self, server_name: str):
        call = self.api.operations.activity(
            OperationActivityQuery(server_name=server_name, status="running")
        )
        if asyncio.iscoroutine(call) or inspect.isawaitable(call):
            return await call
        return call

    async def _is_operation_in_progress(self, server_name: str) -> bool:
        """Check if an active sequence involves operations that should defer hibernation."""
        try:
            activity = await self._query_active_operations(server_name)
            conflicting = {
                OperationName.BACKUP_CREATE,
                OperationName.BACKUP_RESTORE,
                OperationName.SERVER_UPDATE,
                OperationName.BACKUP_REQUEST,
                OperationName.SERVER_RESTART,
                OperationName.SERVER_START,
            }
            for op in activity.active:
                if op.name in conflicting:
                    self.logger.debug(
                        "Active operation %s on %s; deferring hibernation",
                        op.name,
                        server_name,
                    )
                    return True
            return False
        except Exception as exc:
            self.logger.warning(
                "Could not query active operations for %s; deferring hibernation: %s",
                server_name,
                exc,
            )
            return True  # Fail conservatively

    async def _is_server_start_active(self, server_name: str) -> bool:
        """Check whether a SERVER_START operation is currently running for this server."""
        try:
            activity = await self._query_active_operations(server_name)
            return any(op.name == OperationName.SERVER_START for op in activity.active)
        except Exception as exc:
            self.logger.debug("Could not query SERVER_START activity for %s: %s", server_name, exc)
            return False

    async def _waking_motd_prefix(self, server_name: str) -> str:
        """Return a short status prefix for GET /v1/join while a server is waking."""
        try:
            activity = await self._query_active_operations(server_name)
            active_names = {op.name for op in activity.active}
            if OperationName.SERVER_UPDATE in active_names:
                return "[Updating...]"
            if (
                OperationName.BACKUP_CREATE in active_names
                or OperationName.BACKUP_REQUEST in active_names
            ):
                return "[Backing up...]"
        except Exception:
            pass
        return "[Starting...]"

    async def _discovery_response(self, rt: Runtime) -> bytes | None:
        if rt.cached_response is None:
            return None

        is_waking = rt.state in ("WAKING", "STARTING") or (
            rt.wake_task is not None and not rt.wake_task.done()
        )
        if not is_waking or rt.metadata is None:
            return rt.cached_response

        prefix = await self._waking_motd_prefix(rt.name)
        payload = dict(rt.metadata)
        payload["players"] = 0
        payload["name"] = f"{prefix} {payload['name']}"
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return self._build_http_json_response(body)

    async def _open_listener(self, rt: Runtime, host: str, port: int) -> bool:
        try:
            listener = await asyncio.start_server(
                lambda r, w: self._handle(rt, r, w), host, port, limit=8192
            )
            rt.listener = listener
            rt.bound_host = host
            rt.bound_port = port
            rt.state = "SLEEPING"
            rt.stats.last_error = None
            self.logger.info("Sleeping listener for %s bound to %s:%d", rt.name, host, port)
            return True
        except OSError as exc:
            rt.state = "PORT_BUSY"
            rt.bound_host = None
            rt.bound_port = None
            rt.stats.last_error = f"Cannot bind {host}:{port}: {exc}"
            self.logger.warning(
                "Cannot bind sleeping listener for %s on %s:%d: %s", rt.name, host, port, exc
            )
            return False

    async def _close_listener(self, rt: Runtime):
        if rt.listener is not None:
            listener = rt.listener
            rt.listener = None
            rt.bound_host = None
            rt.bound_port = None
            listener.close()
            # Do not wait_closed(): allows active accepted requests to finish without blocking
            self.logger.info("Closed sleeping listener for %s (active requests may finish)", rt.name)

    async def _cleanup_runtime(self, rt: Runtime):
        """Clean up all listeners and tasks for a runtime."""
        await self._close_listener(rt)
        if rt.wake_task and not rt.wake_task.done():
            rt.wake_task.cancel()
            with suppress(asyncio.CancelledError):
                await rt.wake_task
            rt.wake_task = None
        if rt.start_task and not rt.start_task.done():
            rt.start_task.cancel()
            with suppress(asyncio.CancelledError):
                await rt.start_task

    @staticmethod
    def _validated_metadata(data: Any) -> dict[str, Any]:
        if not isinstance(data, dict) or not REQUIRED_METADATA.issubset(data):
            raise ValueError("Incomplete NetherNet metadata payload")
        if type(data["protocol"]) is not int or data["protocol"] <= 0:
            raise ValueError("Invalid protocol")
        for key in ("players", "maxPlayers", "gameType"):
            if type(data[key]) is not int or data[key] < 0:
                raise ValueError(f"Invalid {key}")
        for key in ("name", "version", "level"):
            if not isinstance(data[key], str):
                raise ValueError(f"Invalid {key}")
        return data

    @staticmethod
    async def _reply(
        writer: asyncio.StreamWriter,
        status: str,
        body: bytes | str,
        mime: str = "text/plain",
    ):
        if isinstance(body, str):
            body = body.encode("utf-8")
        header = (
            f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {mime}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1")
        writer.write(header + body)
        await writer.drain()

    # -------------------------------------------------------------------------
    # HTTP Protocol & Backend Communication
    # -------------------------------------------------------------------------

    async def _read_request(
        self, reader: asyncio.StreamReader
    ) -> tuple[str, str, str, dict[str, str], bytes]:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5.0)
        if len(head) > 8192:
            raise ValueError("Headers too long")
        first, *rest = head[:-4].split(b"\r\n")
        method, target, version = first.decode("ascii").split(" ")
        if version != "HTTP/1.1" or method not in ("GET", "POST"):
            raise ValueError("Unsupported HTTP request")
        uri = urlsplit(target)
        path = uri.path
        if uri.scheme or uri.netloc or uri.fragment or not target.startswith("/"):
            raise ValueError("Unsupported request target")
        if path != "/v1/join" and not (path.startswith("/v1/join/") and len(path) <= 270):
            raise ValueError("Unsupported path")
        headers: dict[str, str] = {}
        for line in rest:
            key, sep, value = line.partition(b":")
            if not sep:
                raise ValueError("Malformed header")
            key = key.decode("ascii").lower()
            if key in headers:
                raise ValueError("Duplicate header")
            headers[key] = value.strip().decode("latin-1")
        if "transfer-encoding" in headers:
            raise ValueError("Chunked request not supported")
        length = int(headers.get("content-length", "0"))
        if length < 0 or length > 65536:
            raise ValueError("Invalid request size")
        body = await asyncio.wait_for(reader.readexactly(length), 5.0) if length > 0 else b""
        return method, path, target, headers, body

    @staticmethod
    async def _read_http_response(reader: asyncio.StreamReader, timeout: float = 8.0) -> bytes:
        """Read a bounded, complete HTTP response from BDS according to HTTP/1.1 framing."""
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        if len(head) > 8192:
            raise ValueError("Backend response headers exceed 8KB")

        lines = head[:-4].split(b"\r\n")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            key, sep, value = line.partition(b":")
            if sep:
                headers[key.decode("ascii", errors="replace").lower()] = value.strip().decode("latin-1")

        # Framing 1: Explicit Content-Length
        if "content-length" in headers:
            try:
                length = int(headers["content-length"])
            except ValueError:
                raise ValueError("Malformed Content-Length in backend response")
            if length < 0 or length > 131072:
                raise ValueError(f"Backend response body too large: {length}")
            body = await asyncio.wait_for(reader.readexactly(length), timeout) if length > 0 else b""
            return head + body

        # Framing 2: Chunked Transfer-Encoding (de-chunk and rewrite headers safely)
        if headers.get("transfer-encoding", "").lower() == "chunked":
            chunks: list[bytes] = []
            total = 0
            while True:
                size_line = await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout)
                chunk_size = int(size_line.strip().split(b";")[0], 16)
                if chunk_size == 0:
                    while True:
                        trailer_line = await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout)
                        if trailer_line == b"\r\n":
                            break
                    break
                total += chunk_size
                if total > 131072:
                    raise ValueError("Chunked response exceeded 128KB limit")
                chunk_data = await asyncio.wait_for(reader.readexactly(chunk_size), timeout)
                await asyncio.wait_for(reader.readexactly(2), timeout)
                chunks.append(chunk_data)

            body = b"".join(chunks)
            rebuilt_lines = [lines[0]]
            for line in lines[1:]:
                key, sep, _ = line.partition(b":")
                if sep and key.strip().lower() in (b"transfer-encoding", b"content-length"):
                    continue
                rebuilt_lines.append(line)
            rebuilt_lines.append(f"Content-Length: {len(body)}".encode("latin-1"))
            return b"\r\n".join(rebuilt_lines) + b"\r\n\r\n" + body

        # Framing 3: Connection: close (read until EOF)
        if headers.get("connection", "").lower() == "close":
            chunks = []
            total = 0
            while total <= 131072:
                chunk = await asyncio.wait_for(reader.read(8192), timeout)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > 131072:
                raise ValueError("Backend response exceeded 128KB limit")
            return head + b"".join(chunks)

        raise ValueError(
            "Backend response lacks valid framing (no Content-Length, Chunked, or Connection: close)"
        )

    async def _backend(
        self,
        rt: Runtime,
        method: str,
        path: str,
        body: bytes = b"",
        content_type: str | None = None,
        *,
        host_header: str | None = None,
        connect_timeout: float = 3.0,
        read_timeout: float = 8.0,
    ) -> bytes:
        port = rt.desired_port
        if not port:
            raise ValueError(f"No port configured for {rt.name}")
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(rt.config.backend_host, port), connect_timeout
        )
        try:
            backend_host = rt.config.backend_host
            authority = f"[{backend_host}]" if ":" in backend_host else backend_host
            host = host_header or f"{authority}:{port}"
            header_lines = [
                f"{method} {path} HTTP/1.1",
                f"Host: {host}",
                "Connection: close",
            ]
            if body or method == "POST":
                header_lines.append(f"Content-Length: {len(body)}")
            if content_type:
                header_lines.append(f"Content-Type: {content_type}")

            req = ("\r\n".join(header_lines) + "\r\n\r\n").encode("latin-1")
            writer.write(req + body)
            await writer.drain()

            return await self._read_http_response(reader, timeout=read_timeout)
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def _forward_join(
        self,
        rt: Runtime,
        path: str,
        body: bytes,
        content_type: str | None,
        host_header: str | None,
    ) -> bytes:
        """Forward an SDP POST to BDS with brief retries for post-boot readiness races."""
        last_exc: Exception | None = None
        for attempt in range(1, POST_FORWARD_ATTEMPTS + 1):
            try:
                response = await self._backend(
                    rt,
                    "POST",
                    path,
                    body,
                    content_type,
                    host_header=host_header,
                    connect_timeout=2.0,
                    read_timeout=8.0,
                )
                status_line = response.split(b"\r\n", 1)[0]
                if b" 503 " in status_line and attempt < POST_FORWARD_ATTEMPTS:
                    await asyncio.sleep(POST_FORWARD_RETRY_DELAY)
                    continue
                return response
            except ConnectionRefusedError as exc:
                last_exc = exc
                if attempt < POST_FORWARD_ATTEMPTS:
                    await asyncio.sleep(POST_FORWARD_RETRY_DELAY)
                    continue
                raise
        raise last_exc or RuntimeError("Failed to forward SDP join to BDS")

    async def _refresh(self, rt: Runtime, *, connect_timeout: float = 3.0) -> bool:
        try:
            response = await self._backend(
                rt, "GET", "/v1/join", connect_timeout=connect_timeout
            )
            head, sep, body = response.partition(b"\r\n\r\n")
            if not sep or b" 200 " not in head.split(b"\r\n", 1)[0]:
                raise ValueError("No HTTP 200 from BDS")

            if not body.strip():
                raise ValueError("BDS returned empty response body")

            # Preserve exact raw body bytes and key order from BDS, only zeroing players count
            cached_body = re.sub(rb'"players"\s*:\s*\d+', b'"players":0', body, count=1)
            rt.metadata = self._validated_metadata(json.loads(cached_body))
            rt.cached_body = cached_body
            rt.cached_response = self._build_http_json_response(cached_body)
            rt.stats.last_refresh = time.monotonic()
            rt.stats.last_error = None
            await self._save_persisted_cache(rt.name, cached_body)
            return True
        except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            self.logger.debug("Metadata refresh for %s failed: %s", rt.name, exc)
            return False

    # -------------------------------------------------------------------------
    # Server Lifecycle & Wakeup Handling
    # -------------------------------------------------------------------------

    def _on_wake_done(self, name: str, task: asyncio.Task) -> None:
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                self.logger.debug("Wake task for %s ended with error: %s", name, exc)
        self._schedule_reconcile(name, "wake finished")

    async def _start_for_wake(self, rt: Runtime) -> None:
        result = await self.api.server.start(request={"server_name": rt.name})
        if result.status != "success":
            raise RuntimeError(f"BSM server start failed: {result.message}")

    def _on_start_done(self, rt: Runtime, task: asyncio.Task) -> None:
        if not task.cancelled() and (exc := task.exception()) is not None:
            self.logger.warning("BSM start for %s failed: %s", rt.name, exc)
        self._schedule_reconcile(rt.name, "start finished")

    async def _signaling_ready(self, rt: Runtime) -> bool:
        try:
            async with asyncio.timeout(1.0):
                response = await self._backend(rt, "GET", "/v1/join")
        except (OSError, TimeoutError, ValueError, EOFError, asyncio.LimitOverrunError):
            return False
        return response.split(b"\r\n", 1)[0].split()[1:2] == [b"200"]

    async def _wake(self, rt: Runtime, timeout: int):
        start_time = time.monotonic()
        rt.state = "WAKING"
        try:
            summary = await asyncio.wait_for(self._summary(rt), timeout=15.0)
            status = summary.status.upper()
            if status == "RUNNING":
                await self._close_listener(rt)
                rt.port_released_for_start = True
            elif status != "STARTING" and (rt.start_task is None or rt.start_task.done()):
                rt.start_task = asyncio.create_task(
                    self._start_for_wake(rt), name=f"nethernet-start-{rt.name}"
                )
                rt.start_task.add_done_callback(lambda task: self._on_start_done(rt, task))

            loop = asyncio.get_running_loop()
            readiness_deadline = loop.time() + timeout if status == "STARTING" else None
            while True:
                if rt.start_task is not None and rt.start_task.done():
                    start_task, rt.start_task = rt.start_task, None
                    start_task.result()
                    # Fallback for a start that completed without the pre-start hook.
                    if not rt.port_released_for_start:
                        await self._close_listener(rt)
                        rt.port_released_for_start = True
                if readiness_deadline is not None and loop.time() >= readiness_deadline:
                    raise TimeoutError(
                        f"{rt.name} did not reach BSM RUNNING status and NetherNet readiness "
                        f"within {timeout}s (last BSM status: {status})"
                    )
                if rt.port_released_for_start or rt.listener is None:
                    if readiness_deadline is None:
                        readiness_deadline = loop.time() + timeout
                    async with asyncio.timeout_at(readiness_deadline):
                        status = (await self._summary(rt)).status.upper()
                        ready = status == "RUNNING" and await self._signaling_ready(rt)
                    if not ready:
                        await asyncio.sleep(WAKE_POLL_INTERVAL)
                        continue
                    duration = time.monotonic() - start_time
                    rt.state = "RUNNING"
                    rt.port_released_for_start = False
                    rt.idle_since = None
                    rt.stats.last_wake_at = time.time()
                    rt.stats.last_wake_duration = duration
                    rt.stats.total_wakes += 1
                    rt.stats.last_error = None
                    self.logger.info(
                        "NetherNet signaling ready for %s on port %s in %.2fs (BSM status RUNNING)",
                        rt.name,
                        rt.desired_port,
                        duration,
                    )
                    return
                await asyncio.sleep(WAKE_POLL_INTERVAL)
        except asyncio.CancelledError:
            rt.port_released_for_start = False
            rt.state = "ERROR"
            rt.stats.last_error = "Wake cancelled"
            self.logger.warning("Wake task cancelled for %s", rt.name)
            raise
        except Exception as exc:
            rt.port_released_for_start = False
            rt.state = "ERROR"
            rt.stats.last_error = f"Wake error: {exc}"
            self.logger.exception("Wake failed for %s: %s", rt.name, exc)
            raise

    async def _handle(
        self, rt: Runtime, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ):
        try:
            sock = writer.get_extra_info("socket")
            if sock is not None:
                with suppress(OSError):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

            method, path, target, headers, body = await self._read_request(reader)

            if method == "GET" and path == "/v1/join":
                payload = await self._discovery_response(rt)
                if payload is None:
                    await self._reply(
                        writer,
                        "503 Service Unavailable",
                        "No cached NetherNet metadata; start BDS once to populate discovery cache",
                    )
                else:
                    writer.write(payload)
                    await writer.drain()
                return

            if method == "POST" and path.startswith("/v1/join/"):
                content_type = headers.get("content-type", "").split(";")[0].strip().lower()
                if content_type != "application/sdp":
                    await self._reply(writer, "415 Unsupported Media Type", "Expected application/sdp")
                    return

                join_started = time.monotonic()
                async with rt.lock:
                    if rt.wake_task is None or rt.wake_task.done():
                        self.logger.info(
                            "Minecraft SDP join received for %s on %s; scheduling wake",
                            rt.name,
                            path,
                        )
                        rt.wake_task = asyncio.create_task(
                            self._wake(rt, rt.config.startup_timeout),
                            name=f"nethernet-wake-{rt.name}",
                        )
                        rt.wake_task.add_done_callback(
                            lambda t, server_name=rt.name: self._on_wake_done(server_name, t)
                        )
                    task = rt.wake_task

                try:
                    # Shield wake task: client disconnection will not terminate server startup.
                    # Do NOT read from `reader` or check `reader.at_eof()` here—clients may
                    # half-close their write side after sending POST while awaiting the response.
                    await asyncio.shield(task)
                    if writer.is_closing():
                        raise ConnectionResetError

                    response = await self._forward_join(
                        rt, target, body, headers.get("content-type"), headers.get("host")
                    )
                    writer.write(response)
                    await writer.drain()
                    self.logger.info(
                        "Forwarded NetherNet join for %s in %.2fs (backend %s)",
                        rt.name,
                        time.monotonic() - join_started,
                        response.split(b"\r\n", 1)[0].decode("ascii", errors="replace"),
                    )
                except (ConnectionResetError, BrokenPipeError):
                    self.logger.info(
                        "Client disconnected before %s join response after %.2fs",
                        rt.name,
                        time.monotonic() - join_started,
                    )
                except Exception as exc:
                    self.logger.warning("Join forwarding failed for %s: %s", rt.name, exc)
                    with suppress(Exception):
                        await self._reply(
                            writer, "503 Service Unavailable", "Server starting; retry shortly"
                        )
                return

            await self._reply(writer, "404 Not Found", "Not found")
        except (
            ValueError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            TimeoutError,
        ) as exc:
            self.logger.debug("Invalid NetherNet request for %s: %s", rt.name, exc)
            with suppress(Exception):
                await self._reply(writer, "400 Bad Request", "Invalid request")
        except Exception:
            self.logger.exception("NetherNet request handling error for %s", rt.name)
            with suppress(Exception):
                await self._reply(writer, "503 Service Unavailable", "Unavailable")
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    # -------------------------------------------------------------------------
    # Reconciliation Engine
    # -------------------------------------------------------------------------

    async def _reconcile(self, rt: Runtime, settings: PluginSettings):
        async with rt.reconcile_lock:
            await self._reconcile_locked(rt, settings)

    async def _reconcile_locked(self, rt: Runtime, settings: PluginSettings):
        # 1. Update network targets
        try:
            server_cfg = await self._server_settings(rt.name)
            port, desired_host, backend_host = await self._resolve_network_targets(
                rt, settings, server_cfg
            )
            rt.desired_port = port
            rt.config.desired_host = desired_host
            rt.config.backend_host = backend_host
        except Exception as exc:
            self.logger.warning("Could not read targets for %s: %s", rt.name, exc)
            if rt.desired_port is None:
                rt.state = "ERROR"
                rt.stats.last_error = f"Target lookup failed: {exc}"
                return
            port = rt.desired_port

        # 2. Check if active wake task is executing
        if any(task is not None and not task.done() for task in (rt.wake_task, rt.start_task)):
            return

        # 3. Query actual BSM server status
        summary = await self._summary(rt)
        rt.player_count = summary.player_count or 0
        status = summary.status.upper()

        if status == "RUNNING":
            rt.port_released_for_start = False
            await self._close_listener(rt)
            rt.state = "RUNNING"

            if time.monotonic() - rt.stats.last_refresh >= REFRESH_INTERVAL:
                await self._refresh(rt)

            if not summary.players_available or summary.player_count:
                rt.idle_since = None
                return

            now = time.monotonic()
            if rt.idle_since is None:
                rt.idle_since = now

            if now - rt.idle_since < rt.config.idle_seconds:
                return

            if rt.cached_response is None:
                self.logger.warning(
                    "Cannot hibernate %s without cached metadata; deferring", rt.name
                )
                rt.idle_since = None
                return

            if await self._is_operation_in_progress(rt.name):
                rt.idle_since = None
                return

            latest = await self._summary(rt)
            if (
                latest.status.upper() == "RUNNING"
                and latest.players_available
                and (latest.player_count or 0) == 0
            ):
                rt.state = "STOPPING"
                self.logger.info(
                    "Server %s idle for %ds; initiating hibernation stop",
                    rt.name,
                    rt.config.idle_seconds,
                )
                try:
                    resp = await self.api.server.stop(request={"server_name": rt.name})
                    if resp.status == "success":
                        rt.stats.total_idle_stops += 1
                        rt.stats.last_error = None
                    else:
                        rt.stats.last_error = f"Stop failed: {resp.message}"
                except Exception as exc:
                    rt.stats.last_error = f"Stop error: {exc}"
                    self.logger.warning("Failed to stop %s: %s", rt.name, exc)
                finally:
                    rt.idle_since = None
            return

        if status not in ("STOPPED", "OFFLINE"):
            rt.idle_since = None
            if status == "STARTING":
                rt.state = "STARTING"
                await self._close_listener(rt)
            else:
                rt.state = "STOPPING"
            return

        # Server is stopped; do not re-bind if port was just released for an active start
        if rt.port_released_for_start:
            if await self._is_server_start_active(rt.name):
                rt.state = "STARTING"
                return
            rt.port_released_for_start = False

        rt.idle_since = None
        if rt.cached_response is None:
            rt.state = "UNCACHED"
            await self._close_listener(rt)
            return

        # If listener bound address changed or stopped serving, close it to rebind
        if rt.listener is not None:
            if (
                rt.bound_port != port
                or rt.bound_host != rt.config.desired_host
                or not rt.listener.is_serving()
            ):
                self.logger.info(
                    "Rebinding listener for %s (current: %s:%s, desired: %s:%s)",
                    rt.name,
                    rt.bound_host,
                    rt.bound_port,
                    rt.config.desired_host,
                    port,
                )
                await self._close_listener(rt)

        if rt.listener is None:
            await self._open_listener(rt, rt.config.desired_host, port)
        else:
            rt.state = "SLEEPING"

    def _schedule_reconcile(self, name: str, reason: str):
        if self._closed or name not in self._runtimes:
            return

        async def run():
            try:
                settings = await self._settings()
                rt = self._runtimes.get(name)
                if rt is not None and name in settings.servers:
                    await self._reconcile(rt, settings)
            except Exception:
                self.logger.exception("Immediate reconciliation failed for %s (%s)", name, reason)

        task = asyncio.create_task(run(), name=f"nethernet-reconcile-{name}")
        self._event_tasks.add(task)
        task.add_done_callback(self._event_tasks.discard)

    def _schedule_full_sync(self, reason: str):
        if self._closed:
            return

        async def run():
            try:
                await self.poll()
            except Exception:
                self.logger.exception("Full sync failed (%s)", reason)

        task = asyncio.create_task(run(), name="nethernet-full-sync")
        self._event_tasks.add(task)
        task.add_done_callback(self._event_tasks.discard)

    # -------------------------------------------------------------------------
    # App Event Handlers
    # -------------------------------------------------------------------------

    @app_event("before_server_start", priority=-1000)
    async def before_server_start(self, server_name: str | None = None, **kwargs):
        """Release the sleeping port last (after pre-start update/backup hooks finish)."""
        if not server_name or server_name not in self._runtimes:
            return
        rt = self._runtimes[server_name]
        async with rt.reconcile_lock:
            self.logger.info(
                "BSM before_server_start (priority=-1000) for %s: releasing sleeping listener",
                server_name,
            )
            rt.port_released_for_start = True
            await self._close_listener(rt)
            rt.state = "STARTING"
            rt.idle_since = None

    @app_event("after_server_start")
    async def after_server_start(self, server_name: str | None = None, **kwargs):
        if server_name in self._runtimes:
            self.logger.debug("BSM after_server_start for %s", server_name)
            self._schedule_reconcile(server_name, "after_server_start")

    @app_event("after_server_stop")
    async def after_server_stop(self, server_name: str | None = None, **kwargs):
        if server_name in self._runtimes:
            rt = self._runtimes[server_name]
            rt.port_released_for_start = False
            self.logger.debug("BSM after_server_stop for %s", server_name)
            self._schedule_reconcile(server_name, "after_server_stop")

    @app_event("after_plugin_settings_update")
    async def after_plugin_settings_update(self, **kwargs):
        self.logger.debug("Settings updated; triggering immediate full sync")
        self._schedule_full_sync("after_plugin_settings_update")

    @app_event("after_properties_change")
    async def after_properties_change(self, server_name: str | None = None, **kwargs):
        if server_name:
            self.logger.debug(
                "Properties changed for %s; triggering immediate reconciliation", server_name
            )
            self._schedule_reconcile(server_name, "after_properties_change")

    # -------------------------------------------------------------------------
    # Periodic Poll Loop & Unload
    # -------------------------------------------------------------------------

    @task_loop(POLL_CADENCE_SECONDS)
    async def poll(self):
        if self._closed:
            return
        async with self._poll_lock:
            try:
                settings = await self._settings()

                if not settings.servers:
                    for rt in list(self._runtimes.values()):
                        await self._cleanup_runtime(rt)
                    self._runtimes.clear()
                    return

                valid_resp = await self.api.server.get_valid_names(request={})
                all_servers = set(valid_resp.server_names)
                active_names = {name for name in settings.servers if name in all_servers}

                # Prune removed or unselected runtimes
                for name in list(self._runtimes):
                    if name not in active_names:
                        rt = self._runtimes.pop(name)
                        await self._cleanup_runtime(rt)

                # Reconcile active runtimes
                for name in sorted(active_names):
                    try:
                        server_cfg = await self._server_settings(name)
                        idle_sec = (
                            server_cfg.idle_seconds
                            if server_cfg.idle_seconds is not None
                            else settings.idle_seconds
                        )
                        startup_to = (
                            server_cfg.startup_timeout
                            if server_cfg.startup_timeout is not None
                            else settings.startup_timeout
                        )

                        config = RuntimeConfig(
                            desired_host=settings.public_host,
                            backend_host="127.0.0.1",
                            idle_seconds=idle_sec,
                            startup_timeout=startup_to,
                        )

                        rt = self._runtimes.get(name)
                        if rt is None:
                            rt = Runtime(name=name, config=config)
                            self._hydrate_runtime_cache(rt)
                            self._runtimes[name] = rt
                        else:
                            rt.config.idle_seconds = idle_sec
                            rt.config.startup_timeout = startup_to

                        await self._reconcile(rt, settings)
                    except Exception:
                        self.logger.exception("Reconciliation failed for %s", name)
            except Exception:
                self.logger.exception("NetherNet periodic polling cycle failed")

    @app_event("on_unload")
    async def unload(self, **kwargs):
        self._closed = True
        for task in list(self._event_tasks):
            task.cancel()
        if self._event_tasks:
            await asyncio.gather(*self._event_tasks, return_exceptions=True)
        self._event_tasks.clear()

        for rt in list(self._runtimes.values()):
            await self._cleanup_runtime(rt)
        self._runtimes.clear()
