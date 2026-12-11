"""Smart parallel Plex server discovery, probing, SSL fallback, and TTL cache."""

from __future__ import annotations

import concurrent.futures
import json
import time
import urllib.parse
from dataclasses import asdict
from typing import Any, Optional

from resources.lib.plex_direct.auth import build_plex_headers
from resources.lib.plex_direct.http_client import (
    HttpError,
    PlexHttpClient,
    SslVerificationError,
)
from resources.lib.plex_direct.models import (
    PlexConnection,
    PlexServer,
    ResolvedConnection,
)

PLEX_RESOURCES_URL = "https://plex.tv/api/v2/resources"
VALID_SSL_MODES = ("auto", "strict", "insecure")

PRIORITY_MANUAL = 0
PRIORITY_LOCAL = 1
PRIORITY_REMOTE_DIRECT = 2
PRIORITY_REMOTE_IP = 3
PRIORITY_RELAY = 4


def _normalize_base_url(url: str) -> str:
    text = url.strip().rstrip("/")
    if not text:
        return ""
    if "://" not in text:
        text = f"http://{text}"
    return text.rstrip("/")


def _format_host(address: str) -> str:
    if ":" in address and not address.startswith("["):
        return f"[{address}]"
    return address


def _classify_connection(local: bool, relay: bool) -> tuple[int, str]:
    if relay:
        return PRIORITY_RELAY, "relay"
    if local:
        return PRIORITY_LOCAL, "local"
    return PRIORITY_REMOTE_DIRECT, "remote_direct"


def _parse_connection_dict(raw: dict[str, Any]) -> Optional[PlexConnection]:
    protocol = str(raw.get("protocol") or "https").lower()
    address = str(raw.get("address") or "").strip()
    try:
        port = int(raw.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    local = bool(raw.get("local", False))
    relay = bool(raw.get("relay", False))
    priority, kind = _classify_connection(local=local, relay=relay)

    uri = _normalize_base_url(str(raw.get("uri") or ""))
    if not uri and address and port > 0:
        uri = f"{protocol}://{_format_host(address)}:{port}"
    if not uri:
        return None

    return PlexConnection(
        uri=uri,
        protocol=protocol,
        address=address,
        port=port,
        local=local,
        relay=relay,
        priority=priority,
        kind=kind,
    )


def _make_manual_connection(manual_url: str) -> Optional[PlexConnection]:
    clean_url = _normalize_base_url(manual_url)
    if not clean_url:
        return None
    parts = urllib.parse.urlsplit(clean_url)
    protocol = (parts.scheme or "http").lower()
    address = parts.hostname or ""
    if parts.port is not None:
        port = int(parts.port)
    elif protocol == "https":
        port = 443
    else:
        port = 80
    return PlexConnection(
        uri=clean_url,
        protocol=protocol,
        address=address,
        port=port,
        local=False,
        relay=False,
        priority=PRIORITY_MANUAL,
        kind="manual",
    )


class ConnectionCache:
    """In-memory 5-minute TTL cache for a resolved Plex server connection."""

    def __init__(self, ttl_s: float = 300.0) -> None:
        self._ttl_s = float(ttl_s)
        self._conn: Optional[ResolvedConnection] = None

    def get(self, now: Optional[float] = None) -> Optional[ResolvedConnection]:
        """Return the cached connection if present and within TTL, else None."""
        if self._conn is None:
            return None
        current_now = time.time() if now is None else float(now)
        if current_now - self._conn.resolved_at >= self._ttl_s:
            self._conn = None
            return None
        return self._conn

    def set(self, conn: ResolvedConnection) -> None:
        """Store a resolved connection in the cache."""
        self._conn = conn

    def invalidate(self) -> None:
        """Clear any cached connection immediately."""
        self._conn = None

    def to_json(self) -> str:
        """Serialize the cached connection as JSON (or 'null' when empty)."""
        if self._conn is None:
            return "null"
        return json.dumps(asdict(self._conn))

    def from_json(self, raw: str) -> Optional[ResolvedConnection]:
        """Restore a cached connection from JSON, returning None if empty or invalid."""
        if not raw or not raw.strip():
            self._conn = None
            return None
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                self._conn = None
                return None
            conn = ResolvedConnection(
                base_url=_normalize_base_url(str(data["base_url"])),
                token=str(data["token"]),
                verify_ssl=bool(data["verify_ssl"]),
                kind=str(data["kind"]),
                latency_ms=int(data["latency_ms"]),
                server_name=str(data["server_name"]),
                machine_id=str(data["machine_id"]),
                resolved_at=float(data["resolved_at"]),
            )
        except (ValueError, TypeError, KeyError):
            self._conn = None
            return None
        self._conn = conn
        return conn


class ConnectionResolver:
    """Discovers Plex servers, prioritizes routes, probes in parallel, and handles SSL fallback."""

    def __init__(
        self,
        http_client: PlexHttpClient,
        client_id: str,
        timeout_s: float = 3.0,
        ssl_mode: str = "auto",
        allow_relay: bool = True,
    ) -> None:
        normalized_ssl = (ssl_mode or "auto").strip().lower()
        if normalized_ssl not in VALID_SSL_MODES:
            raise ValueError(f"Unsupported ssl_mode: {ssl_mode!r}")
        self._http_client = http_client
        self._client_id = client_id
        self._timeout_s = float(timeout_s)
        self._ssl_mode = normalized_ssl
        self._allow_relay = bool(allow_relay)

    def discover_servers(self, account_token: str) -> list[PlexServer]:
        """Query plex.tv/api/v2/resources and return discovered Plex Media Servers."""
        response = self._http_client.request(
            "GET",
            PLEX_RESOURCES_URL,
            params={"includeHttps": 1, "includeRelay": 1},
            headers=build_plex_headers(self._client_id, token=account_token),
        )
        payload = response.json()
        if not isinstance(payload, list):
            return []

        servers: list[PlexServer] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            provides_tokens = [
                part.strip().lower()
                for part in str(item.get("provides") or "").split(",")
                if part.strip()
            ]
            if "server" not in provides_tokens:
                continue

            raw_conns = item.get("connections") or []
            parsed_conns: list[PlexConnection] = []
            if isinstance(raw_conns, list):
                for raw_conn in raw_conns:
                    if not isinstance(raw_conn, dict):
                        continue
                    parsed = _parse_connection_dict(raw_conn)
                    if parsed is not None:
                        parsed_conns.append(parsed)

            server_token = str(item.get("accessToken") or "").strip() or account_token
            servers.append(
                PlexServer(
                    name=str(item.get("name") or ""),
                    machine_id=str(item.get("clientIdentifier") or ""),
                    access_token=server_token,
                    owned=bool(item.get("owned", False)),
                    connections=tuple(parsed_conns),
                )
            )
        return servers

    def select_server(
        self,
        servers: list[PlexServer],
        preferred_machine_id: str = "",
    ) -> PlexServer:
        """Select the preferred server by machine_id, falling back to first owned then first."""
        if not servers:
            raise RuntimeError("No Plex servers available for this account")
        if preferred_machine_id:
            for server in servers:
                if server.machine_id == preferred_machine_id:
                    return server
        for server in servers:
            if server.owned:
                return server
        return servers[0]

    def build_candidates(
        self,
        server: Optional[PlexServer],
        manual_url: str = "",
    ) -> list[PlexConnection]:
        """Build deduplicated, priority-ordered connection candidates including raw-IP fallbacks."""
        raw_candidates: list[PlexConnection] = []

        manual_conn = _make_manual_connection(manual_url)
        if manual_conn is not None:
            raw_candidates.append(manual_conn)

        if server is not None:
            for conn in server.connections:
                clean_uri = _normalize_base_url(conn.uri)
                if not clean_uri:
                    continue
                if conn.relay and not self._allow_relay:
                    continue

                priority, kind = _classify_connection(local=conn.local, relay=conn.relay)
                raw_candidates.append(
                    PlexConnection(
                        uri=clean_uri,
                        protocol=conn.protocol.lower(),
                        address=conn.address,
                        port=conn.port,
                        local=conn.local,
                        relay=conn.relay,
                        priority=priority,
                        kind=kind,
                    )
                )

                # Synthesize direct raw-IP HTTPS/HTTP fallbacks for remote non-relay routes
                # in case mobile carrier or router DNS blocks *.plex.direct resolution.
                if not conn.local and not conn.relay and conn.address.strip() and conn.port > 0:
                    host = _format_host(conn.address.strip())
                    for scheme in ("https", "http"):
                        raw_candidates.append(
                            PlexConnection(
                                uri=f"{scheme}://{host}:{conn.port}",
                                protocol=scheme,
                                address=conn.address.strip(),
                                port=conn.port,
                                local=False,
                                relay=False,
                                priority=PRIORITY_REMOTE_IP,
                                kind="remote_ip",
                            )
                        )

        deduped: dict[str, PlexConnection] = {}
        for candidate in raw_candidates:
            existing = deduped.get(candidate.uri)
            if existing is None or candidate.priority < existing.priority:
                deduped[candidate.uri] = candidate

        ordered = sorted(
            deduped.values(),
            key=lambda c: (c.priority, 0 if c.protocol == "https" else 1),
        )
        return ordered

    def _probe_single(
        self,
        conn: PlexConnection,
        headers: dict[str, str],
    ) -> tuple[int, bool]:
        probe_url = f"{conn.uri.rstrip('/')}/"
        is_https = conn.uri.lower().startswith("https://")

        def _do_request(verify_ssl: bool) -> tuple[int, bool]:
            started = time.monotonic()
            resp = self._http_client.request(
                "GET",
                probe_url,
                headers=headers,
                timeout_s=self._timeout_s,
                verify_ssl=verify_ssl,
            )
            if not (200 <= resp.status_code < 300):
                raise HttpError(
                    f"Unexpected probe status {resp.status_code}",
                    status_code=resp.status_code,
                    is_network_error=False,
                )
            measured_ms = max(0, int((time.monotonic() - started) * 1000))
            return max(resp.elapsed_ms, measured_ms), verify_ssl

        if not is_https:
            return _do_request(verify_ssl=True)
        if self._ssl_mode == "insecure":
            return _do_request(verify_ssl=False)
        if self._ssl_mode == "strict":
            return _do_request(verify_ssl=True)

        # ssl_mode == "auto": try strict TLS first, then relax on cert/hostname errors.
        try:
            return _do_request(verify_ssl=True)
        except SslVerificationError:
            return _do_request(verify_ssl=False)

    def probe_candidates(
        self,
        candidates: list[PlexConnection],
        token: str,
        server_name: str,
        machine_id: str,
    ) -> ResolvedConnection:
        """Probe all candidate URLs concurrently and return the highest-priority reachable one."""
        if not candidates:
            raise RuntimeError("No connection candidates available to probe")

        headers = build_plex_headers(self._client_id, token=token)
        successes: list[tuple[int, int, int, PlexConnection, bool]] = []
        last_error: Optional[Exception] = None

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(candidates)) as executor:
            future_to_meta = {
                executor.submit(self._probe_single, conn, headers): (idx, conn)
                for idx, conn in enumerate(candidates)
            }
            for future in concurrent.futures.as_completed(future_to_meta):
                idx, conn = future_to_meta[future]
                try:
                    latency_ms, used_verify_ssl = future.result()
                except Exception as exc:
                    last_error = exc
                else:
                    successes.append((conn.priority, latency_ms, idx, conn, used_verify_ssl))

        if not successes:
            detail = str(last_error) if last_error is not None else "no reachable endpoint"
            raise HttpError(
                f"All {len(candidates)} connection candidates failed for '{server_name}': {detail}",
                is_network_error=True,
            )

        _, best_latency, _, best_conn, best_verify_ssl = min(
            successes,
            key=lambda entry: (entry[0], entry[1], entry[2]),
        )
        return ResolvedConnection(
            base_url=best_conn.uri.rstrip("/"),
            token=token,
            verify_ssl=best_verify_ssl,
            kind=best_conn.kind,
            latency_ms=best_latency,
            server_name=server_name,
            machine_id=machine_id,
            resolved_at=time.time(),
        )

    def resolve(
        self,
        account_token: str,
        preferred_machine_id: str = "",
        manual_url: str = "",
        manual_token: str = "",
    ) -> ResolvedConnection:
        """Resolve the best reachable server connection using manual config or plex.tv discovery."""
        clean_account_token = account_token.strip()
        clean_manual_url = _normalize_base_url(manual_url)
        clean_manual_token = manual_token.strip()

        if clean_manual_url and clean_manual_token:
            manual_candidates = self.build_candidates(None, manual_url=clean_manual_url)
            manual_host = urllib.parse.urlsplit(clean_manual_url).hostname or "Manual Server"
            try:
                return self.probe_candidates(
                    manual_candidates,
                    token=clean_manual_token,
                    server_name=manual_host,
                    machine_id="",
                )
            except (HttpError, RuntimeError):
                if not clean_account_token:
                    raise

        if not clean_account_token:
            raise RuntimeError("Plex account token or manual URL and token are required")

        servers = self.discover_servers(clean_account_token)
        server = self.select_server(servers, preferred_machine_id=preferred_machine_id)
        candidates = self.build_candidates(
            server,
            manual_url="" if (clean_manual_url and clean_manual_token) else clean_manual_url,
        )
        return self.probe_candidates(
            candidates,
            token=server.access_token or clean_account_token,
            server_name=server.name,
            machine_id=server.machine_id,
        )
