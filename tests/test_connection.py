from __future__ import annotations

import json
import threading
import time
from typing import Any
from unittest.mock import MagicMock

import pytest

from resources.lib.plex_direct.connection import ConnectionCache, ConnectionResolver
from resources.lib.plex_direct.http_client import (
    HttpError,
    HttpResponse,
    SslVerificationError,
)
from resources.lib.plex_direct.models import (
    PlexConnection,
    PlexServer,
    ResolvedConnection,
)


def _json_response(payload: Any, status_code: int = 200, elapsed_ms: int = 5) -> HttpResponse:
    return HttpResponse(
        status_code=status_code,
        body=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        elapsed_ms=elapsed_ms,
    )


def _ok_response(elapsed_ms: int = 5) -> HttpResponse:
    return HttpResponse(
        status_code=200,
        body=b'{"MediaContainer": {"machineIdentifier": "srv-1"}}',
        headers={"Content-Type": "application/json"},
        elapsed_ms=elapsed_ms,
    )


def test_discover_servers_filters_servers_and_keeps_server_access_token() -> None:
    http_client = MagicMock()
    http_client.request.return_value = _json_response(
        [
            {
                "name": "Pixel Player",
                "provides": "client",
                "clientIdentifier": "client-999",
                "accessToken": "player-token",
                "owned": True,
                "connections": [],
            },
            {
                "name": "Home NAS",
                "provides": "server",
                "clientIdentifier": "machine-owned-1",
                "accessToken": "server-token-owned",
                "owned": True,
                "connections": [
                    {
                        "protocol": "https",
                        "address": "192.0.2.10",
                        "port": 32400,
                        "uri": "https://192-0-2-10.fakehash.plex.direct:32400/",
                        "local": True,
                        "relay": False,
                    },
                    {
                        "protocol": "https",
                        "address": "203.0.113.10",
                        "port": 32400,
                        "uri": "https://203-0-113-10.fakehash.plex.direct:32400",
                        "local": False,
                        "relay": False,
                    },
                ],
            },
            {
                "name": "Friend Server",
                "provides": "server,controller",
                "clientIdentifier": "machine-shared-2",
                "accessToken": "server-token-shared",
                "owned": False,
                "connections": [
                    {
                        "protocol": "https",
                        "address": "198.51.100.25",
                        "port": 443,
                        "uri": "https://198-51-100-25.fakehash.plex.direct:443",
                        "local": False,
                        "relay": True,
                    }
                ],
            },
        ]
    )

    resolver = ConnectionResolver(http_client=http_client, client_id="client-abc")
    servers = resolver.discover_servers("fake-account-token")

    assert len(servers) == 2
    assert servers[0].name == "Home NAS"
    assert servers[0].machine_id == "machine-owned-1"
    assert servers[0].access_token == "server-token-owned"
    assert servers[0].owned is True
    assert len(servers[0].connections) == 2
    assert servers[0].connections[0].uri == "https://192-0-2-10.fakehash.plex.direct:32400"

    assert servers[1].name == "Friend Server"
    assert servers[1].machine_id == "machine-shared-2"
    assert servers[1].access_token == "server-token-shared"
    assert servers[1].owned is False

    http_client.request.assert_called_once()
    args, kwargs = http_client.request.call_args
    method = args[0] if len(args) > 0 else kwargs["method"]
    url = args[1] if len(args) > 1 else kwargs["url"]
    assert method.upper() == "GET"
    assert url == "https://plex.tv/api/v2/resources"
    assert kwargs.get("params") == {"includeHttps": 1, "includeRelay": 1}
    assert kwargs.get("headers", {}).get("X-Plex-Token") == "fake-account-token"


def test_select_server_prefers_saved_id_then_owned() -> None:
    http_client = MagicMock()
    resolver = ConnectionResolver(http_client=http_client, client_id="client-abc")

    shared_first = PlexServer(
        name="Shared A",
        machine_id="shared-a",
        access_token="tok-a",
        owned=False,
        connections=(),
    )
    owned_srv = PlexServer(
        name="My Server",
        machine_id="owned-1",
        access_token="tok-owned",
        owned=True,
        connections=(),
    )
    shared_second = PlexServer(
        name="Shared B",
        machine_id="shared-b",
        access_token="tok-b",
        owned=False,
        connections=(),
    )

    with pytest.raises(RuntimeError):
        resolver.select_server([])

    selected_pref = resolver.select_server(
        [shared_first, owned_srv, shared_second],
        preferred_machine_id="shared-b",
    )
    assert selected_pref == shared_second

    selected_owned = resolver.select_server(
        [shared_first, owned_srv, shared_second],
        preferred_machine_id="non-existent",
    )
    assert selected_owned == owned_srv

    selected_first = resolver.select_server([shared_first, shared_second])
    assert selected_first == shared_first


def test_build_candidates_priority_and_raw_ip_synthesis() -> None:
    server = PlexServer(
        name="Home NAS",
        machine_id="machine-1",
        access_token="tok-1",
        owned=True,
        connections=(
            PlexConnection(
                uri="https://relay.plex.example.invalid:443/",
                protocol="https",
                address="198.51.100.99",
                port=443,
                local=False,
                relay=True,
                priority=4,
                kind="relay",
            ),
            PlexConnection(
                uri="https://203-0-113-10.fakehash.plex.direct:32400/",
                protocol="https",
                address="203.0.113.10",
                port=32400,
                local=False,
                relay=False,
                priority=2,
                kind="remote_direct",
            ),
            PlexConnection(
                uri="https://192-0-2-10.fakehash.plex.direct:32400/",
                protocol="https",
                address="192.0.2.10",
                port=32400,
                local=True,
                relay=False,
                priority=1,
                kind="local",
            ),
        ),
    )

    resolver_with_relay = ConnectionResolver(
        http_client=MagicMock(),
        client_id="client-abc",
        allow_relay=True,
    )
    candidates = resolver_with_relay.build_candidates(
        server,
        manual_url="https://203-0-113-10.fakehash.plex.direct:32400/",
    )

    assert [(c.priority, c.kind, c.uri) for c in candidates] == [
        (0, "manual", "https://203-0-113-10.fakehash.plex.direct:32400"),
        (1, "local", "https://192-0-2-10.fakehash.plex.direct:32400"),
        (3, "remote_ip", "https://203.0.113.10:32400"),
        (3, "remote_ip", "http://203.0.113.10:32400"),
        (4, "relay", "https://relay.plex.example.invalid:443"),
    ]

    # When manual URL is distinct from remote direct, remote_direct appears at priority 2.
    candidates_no_dup = resolver_with_relay.build_candidates(
        server,
        manual_url="http://manual.example.invalid:32400/",
    )
    assert [(c.priority, c.kind, c.uri) for c in candidates_no_dup] == [
        (0, "manual", "http://manual.example.invalid:32400"),
        (1, "local", "https://192-0-2-10.fakehash.plex.direct:32400"),
        (2, "remote_direct", "https://203-0-113-10.fakehash.plex.direct:32400"),
        (3, "remote_ip", "https://203.0.113.10:32400"),
        (3, "remote_ip", "http://203.0.113.10:32400"),
        (4, "relay", "https://relay.plex.example.invalid:443"),
    ]

    resolver_no_relay = ConnectionResolver(
        http_client=MagicMock(),
        client_id="client-abc",
        allow_relay=False,
    )
    candidates_no_relay = resolver_no_relay.build_candidates(server)
    assert all(c.kind != "relay" for c in candidates_no_relay)
    assert [c.priority for c in candidates_no_relay] == [1, 2, 3, 3]


def test_probe_candidates_parallel_prefers_higher_priority_over_faster_relay() -> None:
    active_threads: set[int] = set()
    lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=2.0)

    def fake_request(method: str, url: str, headers=None, timeout_s=None, verify_ssl=True):
        with lock:
            active_threads.add(threading.get_ident())
        assert method == "GET"
        assert timeout_s == 2.5
        assert headers["X-Plex-Token"] == "srv-tok"
        if "relay" in url:
            barrier.wait()
            return _ok_response(elapsed_ms=2)
        if "remote-a" in url:
            barrier.wait()
            time.sleep(0.05)
            return _ok_response(elapsed_ms=60)
        if "remote-b" in url:
            return _ok_response(elapsed_ms=15)
        raise HttpError("unreachable", is_network_error=True)

    http_client = MagicMock()
    http_client.request.side_effect = fake_request

    candidates = [
        PlexConnection(
            uri="https://remote-a.example.invalid:32400",
            protocol="https",
            address="203.0.113.10",
            port=32400,
            local=False,
            relay=False,
            priority=2,
            kind="remote_direct",
        ),
        PlexConnection(
            uri="https://remote-b.example.invalid:32400",
            protocol="https",
            address="203.0.113.11",
            port=32400,
            local=False,
            relay=False,
            priority=2,
            kind="remote_direct",
        ),
        PlexConnection(
            uri="https://relay.example.invalid:443",
            protocol="https",
            address="198.51.100.99",
            port=443,
            local=False,
            relay=True,
            priority=4,
            kind="relay",
        ),
    ]

    resolver = ConnectionResolver(
        http_client=http_client,
        client_id="client-abc",
        timeout_s=2.5,
    )
    resolved = resolver.probe_candidates(
        candidates,
        token="srv-tok",
        server_name="Home NAS",
        machine_id="machine-1",
    )

    assert len(active_threads) >= 2
    assert resolved.base_url == "https://remote-b.example.invalid:32400"
    assert resolved.kind == "remote_direct"
    assert resolved.latency_ms == 15
    assert resolved.verify_ssl is True
    assert resolved.server_name == "Home NAS"
    assert resolved.machine_id == "machine-1"
    assert resolved.token == "srv-tok"


def test_ssl_auto_falls_back_to_unverified_on_raw_ip_when_plex_direct_blocked() -> None:
    server = PlexServer(
        name="Home NAS",
        machine_id="machine-1",
        access_token="srv-tok",
        owned=True,
        connections=(
            PlexConnection(
                uri="https://203-0-113-10.fakehash.plex.direct:32400",
                protocol="https",
                address="203.0.113.10",
                port=32400,
                local=False,
                relay=False,
                priority=2,
                kind="remote_direct",
            ),
        ),
    )

    def make_client(fail_http: bool = True):
        calls: list[tuple[str, bool]] = []

        def fake_request(method: str, url: str, params=None, headers=None, timeout_s=None, verify_ssl=True):
            if url == "https://plex.tv/api/v2/resources":
                return _json_response(
                    [
                        {
                            "name": "Home NAS",
                            "provides": "server",
                            "clientIdentifier": "machine-1",
                            "accessToken": "srv-tok",
                            "owned": True,
                            "connections": [
                                {
                                    "protocol": "https",
                                    "address": "203.0.113.10",
                                    "port": 32400,
                                    "uri": "https://203-0-113-10.fakehash.plex.direct:32400",
                                    "local": False,
                                    "relay": False,
                                }
                            ],
                        }
                    ]
                )
            calls.append((url, verify_ssl))
            if "plex.direct" in url:
                raise HttpError("DNS blocked", is_network_error=True)
            if url.startswith("https://203.0.113.10:32400"):
                if verify_ssl:
                    raise SslVerificationError("hostname mismatch")
                return _ok_response(elapsed_ms=25)
            if fail_http and url.startswith("http://203.0.113.10:32400"):
                raise HttpError("HTTP port not open", is_network_error=True)
            return _ok_response(elapsed_ms=30)

        client = MagicMock()
        client.request.side_effect = fake_request
        return client, calls

    # ssl_mode="auto": falls back to verify_ssl=False on raw HTTPS IP
    auto_client, auto_calls = make_client(fail_http=True)
    auto_resolver = ConnectionResolver(
        http_client=auto_client,
        client_id="client-abc",
        ssl_mode="auto",
    )
    resolved_auto = auto_resolver.resolve("acct-tok")
    assert resolved_auto.base_url == "https://203.0.113.10:32400"
    assert resolved_auto.verify_ssl is False
    assert resolved_auto.kind == "remote_ip"
    assert ("https://203.0.113.10:32400/", True) in auto_calls
    assert ("https://203.0.113.10:32400/", False) in auto_calls

    # ssl_mode="strict": never disables SSL verification, so rejects raw IP HTTPS cert mismatch
    strict_client, strict_calls = make_client(fail_http=True)
    strict_resolver = ConnectionResolver(
        http_client=strict_client,
        client_id="client-abc",
        ssl_mode="strict",
    )
    with pytest.raises((HttpError, RuntimeError)):
        strict_resolver.probe_candidates(
            strict_resolver.build_candidates(server),
            token="srv-tok",
            server_name="Home NAS",
            machine_id="machine-1",
        )
    assert ("https://203.0.113.10:32400/", False) not in strict_calls

    # ssl_mode="insecure": skips strict check and probes directly with verify_ssl=False
    insecure_client, insecure_calls = make_client(fail_http=True)
    insecure_resolver = ConnectionResolver(
        http_client=insecure_client,
        client_id="client-abc",
        ssl_mode="insecure",
    )
    resolved_insecure = insecure_resolver.probe_candidates(
        insecure_resolver.build_candidates(server),
        token="srv-tok",
        server_name="Home NAS",
        machine_id="machine-1",
    )
    assert resolved_insecure.base_url == "https://203.0.113.10:32400"
    assert resolved_insecure.verify_ssl is False
    assert ("https://203.0.113.10:32400/", True) not in insecure_calls
    assert ("https://203.0.113.10:32400/", False) in insecure_calls


def test_connection_cache_ttl_and_invalidation() -> None:
    cache = ConnectionCache(ttl_s=300.0)
    assert cache.get(now=1000.0) is None

    conn = ResolvedConnection(
        base_url="https://203.0.113.10:32400",
        token="srv-tok",
        verify_ssl=False,
        kind="remote_ip",
        latency_ms=22,
        server_name="Home NAS",
        machine_id="machine-1",
        resolved_at=1000.0,
    )
    cache.set(conn)

    assert cache.get(now=1299.9) == conn
    assert cache.get(now=1300.0) is None

    cache.set(conn)
    assert cache.get(now=1050.0) == conn
    raw = cache.to_json()

    restored_cache = ConnectionCache(ttl_s=300.0)
    restored = restored_cache.from_json(raw)
    assert restored == conn
    assert restored_cache.get(now=1299.0) == conn
    assert restored_cache.get(now=1300.0) is None

    cache.invalidate()
    assert cache.get(now=1050.0) is None
    assert cache.to_json() == "null"
    assert cache.from_json("") is None
    assert cache.from_json("null") is None
    assert cache.from_json("{bad-json") is None
    assert cache.from_json('{"base_url": "https://x.invalid"}') is None


def test_resolve_manual_credentials_direct_and_fallback_to_plex_tv() -> None:
    calls: list[str] = []

    def fake_direct_ok(method: str, url: str, params=None, headers=None, timeout_s=None, verify_ssl=True):
        calls.append(url)
        assert headers["X-Plex-Token"] == "manual-tok"
        return _ok_response(elapsed_ms=8)

    client_direct = MagicMock()
    client_direct.request.side_effect = fake_direct_ok
    resolver_direct = ConnectionResolver(http_client=client_direct, client_id="client-abc")

    resolved = resolver_direct.resolve(
        account_token="",
        manual_url="http://manual.example.invalid:32400/",
        manual_token="manual-tok",
    )
    assert resolved.base_url == "http://manual.example.invalid:32400"
    assert resolved.token == "manual-tok"
    assert resolved.kind == "manual"
    assert calls == ["http://manual.example.invalid:32400/"]

    # When manual_url fails and account_token is present, fall back to plex.tv discovery.
    fallback_calls: list[str] = []

    def fake_fallback(method: str, url: str, params=None, headers=None, timeout_s=None, verify_ssl=True):
        fallback_calls.append(url)
        if url.startswith("http://manual.example.invalid"):
            raise HttpError("manual offline", is_network_error=True)
        if url == "https://plex.tv/api/v2/resources":
            return _json_response(
                [
                    {
                        "name": "Cloud Server",
                        "provides": "server",
                        "clientIdentifier": "machine-cloud",
                        "accessToken": "srv-cloud-tok",
                        "owned": True,
                        "connections": [
                            {
                                "protocol": "https",
                                "address": "203.0.113.55",
                                "port": 32400,
                                "uri": "https://203-0-113-55.fakehash.plex.direct:32400",
                                "local": False,
                                "relay": False,
                            }
                        ],
                    }
                ]
            )
        return _ok_response(elapsed_ms=19)

    client_fallback = MagicMock()
    client_fallback.request.side_effect = fake_fallback
    resolver_fallback = ConnectionResolver(http_client=client_fallback, client_id="client-abc")
    resolved_fb = resolver_fallback.resolve(
        account_token="acct-tok",
        manual_url="http://manual.example.invalid:32400",
        manual_token="manual-tok",
    )
    assert resolved_fb.machine_id == "machine-cloud"
    assert resolved_fb.token == "srv-cloud-tok"
    assert "https://plex.tv/api/v2/resources" in fallback_calls

