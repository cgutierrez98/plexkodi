"""Pure-Python standard-library HTTP/HTTPS client for Plex Direct."""

from __future__ import annotations

import http.client
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Optional


class HttpError(Exception):
    """Raised on HTTP status errors or transport/network failures."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        is_network_error: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.is_network_error = is_network_error


class SslVerificationError(HttpError):
    """Raised when TLS certificate validation fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=None, is_network_error=True)


@dataclass(frozen=True)
class HttpResponse:
    """Completed HTTP response payload and timing metadata."""

    status_code: int
    body: bytes
    headers: dict[str, str]
    elapsed_ms: int

    def json(self) -> Any:
        """Decode response body as UTF-8 JSON."""
        return json.loads(self.body.decode("utf-8"))


def _build_ssl_context(verify_ssl: bool) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not verify_ssl:
        # Disable hostname check before setting CERT_NONE to satisfy Python's ssl guard.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _append_query_params(url: str, params: Optional[dict[str, Any]]) -> str:
    if not params:
        return url
    filtered = {k: v for k, v in params.items() if v is not None}
    if not filtered:
        return url
    encoded = urllib.parse.urlencode(filtered, doseq=True)
    parts = urllib.parse.urlsplit(url)
    query = f"{parts.query}&{encoded}" if parts.query else encoded
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, query, parts.fragment)
    )


def _is_ssl_cert_failure(err: BaseException) -> bool:
    if isinstance(err, ssl.SSLError):
        return True
    if "CERTIFICATE_VERIFY_FAILED" in str(err):
        return True
    if isinstance(err, urllib.error.URLError):
        reason = err.reason
        if isinstance(reason, ssl.SSLError):
            return True
        if "CERTIFICATE_VERIFY_FAILED" in str(reason):
            return True
    return False


class PlexHttpClient:
    """Zero-dependency HTTP/HTTPS client built on urllib.request."""

    def __init__(
        self,
        default_headers: Optional[dict[str, str]] = None,
        timeout_s: float = 10.0,
    ) -> None:
        self._default_headers = dict(default_headers or {})
        self._timeout_s = timeout_s
        self._verified_ssl_context = _build_ssl_context(verify_ssl=True)
        self._unverified_ssl_context = _build_ssl_context(verify_ssl=False)

    def request(
        self,
        method: str,
        url: str,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        data: Optional[bytes] = None,
        timeout_s: Optional[float] = None,
        verify_ssl: bool = True,
    ) -> HttpResponse:
        """Execute an HTTP/HTTPS request and return an HttpResponse."""
        merged_headers = dict(self._default_headers)
        if headers:
            merged_headers.update(headers)

        full_url = _append_query_params(url, params)
        req = urllib.request.Request(
            full_url,
            data=data,
            headers=merged_headers,
            method=method.upper(),
        )
        effective_timeout = self._timeout_s if timeout_s is None else timeout_s
        ssl_context = (
            self._verified_ssl_context if verify_ssl else self._unverified_ssl_context
        )

        started = time.monotonic()
        try:
            resp = urllib.request.urlopen(
                req,
                timeout=effective_timeout,
                context=ssl_context,
            )
            try:
                body = resp.read()
                status_attr = getattr(resp, "status", None)
                status_code = (
                    int(status_attr) if status_attr is not None else int(resp.getcode())
                )
                raw_headers = getattr(resp, "headers", None)
                resp_headers = (
                    {str(k): str(v) for k, v in raw_headers.items()}
                    if raw_headers is not None
                    else {}
                )
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()
        except urllib.error.HTTPError as err:
            try:
                err.close()
            except Exception:
                pass
            raise HttpError(
                f"HTTP {err.code}: {err.reason}",
                status_code=int(err.code),
                is_network_error=False,
            ) from err
        except ssl.SSLError as err:
            raise SslVerificationError(str(err)) from err
        except urllib.error.URLError as err:
            if _is_ssl_cert_failure(err):
                raise SslVerificationError(str(err.reason or err)) from err
            raise HttpError(
                str(err.reason or err),
                status_code=None,
                is_network_error=True,
            ) from err
        except (TimeoutError, OSError, http.client.HTTPException) as err:
            if _is_ssl_cert_failure(err):
                raise SslVerificationError(str(err)) from err
            raise HttpError(
                str(err),
                status_code=None,
                is_network_error=True,
            ) from err

        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        return HttpResponse(
            status_code=status_code,
            body=body,
            headers=resp_headers,
            elapsed_ms=elapsed_ms,
        )
