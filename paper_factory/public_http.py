"""HTTPS-only JSON GET transport for explicitly configured public market data.

There are intentionally no POST/PUT/PATCH/DELETE methods, authentication
headers, private endpoints or order endpoints in this client.
"""
from __future__ import annotations

import errno
import gzip
import io
import json
import re
import time
import zlib
import hashlib
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class PublicDataTransportError(RuntimeError):
    """Raised when a public market-data request fails validation or transport."""

    def __init__(
        self, message: str, *, compressed_bytes: int | None = None,
        decompressed_bytes: int | None = None,
        compressed_bytes_complete: bool | None = None,
        decompressed_bytes_complete: bool | None = None,
    ):
        super().__init__(message)
        self.compressed_bytes = compressed_bytes
        self.decompressed_bytes = decompressed_bytes
        self.compressed_bytes_complete = compressed_bytes_complete
        self.decompressed_bytes_complete = decompressed_bytes_complete


class PublicResponseSizeLimitError(PublicDataTransportError):
    """Raised when a public response exceeds its compressed or expanded size cap."""

    def __init__(
        self, message: str, *, compressed_bytes: int | None = None,
        decompressed_bytes: int | None = None,
        compressed_bytes_complete: bool | None = None,
        decompressed_bytes_complete: bool | None = None,
    ):
        super().__init__(
            message, compressed_bytes=compressed_bytes,
            decompressed_bytes=decompressed_bytes,
            compressed_bytes_complete=compressed_bytes_complete,
            decompressed_bytes_complete=decompressed_bytes_complete,
        )


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _default_opener(request: Request, timeout: int):
    # Reject redirects before following them; post-response checks would be too late.
    return build_opener(_RejectRedirects()).open(request, timeout=timeout)


def _read_bounded_body(response: Any, max_bytes: int) -> tuple[bytes, int, int]:
    """Read identity/gzip JSON bodies with compressed and expanded size bounds."""
    encoded = response.read(max_bytes + 1)
    if len(encoded) > max_bytes:
        raise PublicResponseSizeLimitError(
            "compressed market-data response exceeds configured size limit",
            compressed_bytes=len(encoded),
            compressed_bytes_complete=False,
        )

    content_encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if content_encoding in ("", "identity"):
        return encoded, len(encoded), len(encoded)
    if content_encoding != "gzip":
        raise PublicDataTransportError(
            f"unsupported market-data content encoding: {content_encoding}",
            compressed_bytes=len(encoded), compressed_bytes_complete=True,
        )

    chunks = []
    total = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(encoded), mode="rb") as stream:
            while True:
                chunk = stream.read(min(64 * 1024, max_bytes - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise PublicResponseSizeLimitError(
                        "decompressed market-data response exceeds configured size limit",
                        compressed_bytes=len(encoded),
                        decompressed_bytes=total,
                        compressed_bytes_complete=True,
                        decompressed_bytes_complete=False,
                    )
                chunks.append(chunk)
    except PublicDataTransportError:
        raise
    except (OSError, EOFError, zlib.error) as exc:
        raise PublicDataTransportError(
            "market-data response advertises gzip but contains an invalid gzip stream",
            compressed_bytes=len(encoded), compressed_bytes_complete=True,
        ) from exc
    body = b"".join(chunks)
    return body, len(encoded), len(body)


class PublicJsonClient:
    def __init__(
        self,
        *,
        base_url: str,
        routes: dict[str, str],
        timeout_seconds: int = 10,
        max_response_bytes: int = 2_000_000,
        opener: Callable | None = None,
        observer: Callable[[dict[str, Any]], None] | None = None,
        json_parse_float: Callable[[str], Any] = float,
        max_transport_retries: int = 2,
    ):
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("base_url must be an HTTPS origin without embedded credentials")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("base_url must be an origin only, without path/query/fragment")
        if not isinstance(routes, dict) or not routes:
            raise ValueError("routes must be a non-empty explicit allowlist")
        for key, route in routes.items():
            if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key):
                raise ValueError("route keys must be lowercase identifier strings")
            if not isinstance(route, str):
                raise ValueError(f"{key} route must be a string")
            parsed_route = urlsplit(route)
            decoded_path = unquote(parsed_route.path)
            if (not route.startswith("/") or route.startswith("//")
                    or parsed_route.scheme or parsed_route.netloc
                    or parsed_route.query or parsed_route.fragment
                    or "\\" in decoded_path
                    or any(ord(char) < 32 for char in decoded_path)
                    or any(segment in (".", "..") for segment in decoded_path.split("/"))):
                raise ValueError(f"{key} route must be a safe absolute path")
        if timeout_seconds <= 0 or timeout_seconds > 120:
            raise ValueError("timeout_seconds must be between 1 and 120")
        if max_response_bytes < 1_024 or max_response_bytes > 50_000_000:
            raise ValueError("max_response_bytes must be between 1024 and 50000000")
        if type(max_transport_retries) is not int or not 0 <= max_transport_retries <= 5:
            raise ValueError("max_transport_retries must be an integer between 0 and 5")
        self.base_url = f"https://{parsed.netloc}"
        self.host = parsed.hostname.lower()
        self.netloc = parsed.netloc.lower()
        self.routes = dict(routes)
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self.max_transport_retries = max_transport_retries
        self.opener = opener or _default_opener
        self.observer = observer
        if not callable(json_parse_float):
            raise ValueError("json_parse_float must be callable")
        self.json_parse_float = json_parse_float

    @staticmethod
    def _is_retryable_transport_error(exc: Exception) -> bool:
        """Retry only transient connection failures for idempotent public GETs."""
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, (TimeoutError, ConnectionError)):
            return True
        if isinstance(reason, OSError):
            return reason.errno in {
                errno.ECONNRESET, errno.ECONNABORTED, errno.ETIMEDOUT,
                errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EPIPE,
            }
        return False

    def _emit_request_metrics(
        self, *, route_key: str, params: dict[str, Any] | None,
        started_at: str, started_ns: int, status: int | None,
        compressed_bytes: int | None, decompressed_bytes: int | None,
        compressed_bytes_complete: bool | None,
        decompressed_bytes_complete: bool | None,
        outcome: str, error_class: str | None = None,
        retry_after: str | None = None,
        json_parse_ms: float | None = None,
        transport_attempts: int = 0,
    ) -> None:
        if self.observer is None:
            return
        values = params or {}
        cursor = values.get("after_cursor")
        event = {
            "event": "http_request",
            "route": route_key,
            "protocol_version": values.get("version"),
            "closed": values.get("closed"),
            "requested_page_limit": values.get("limit"),
            "cursor_sha256": hashlib.sha256(str(cursor).encode("utf-8")).hexdigest()
                if cursor is not None else None,
            "started_at": started_at,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "elapsed_ms": round((time.perf_counter_ns() - started_ns) / 1_000_000, 3),
            "http_status": status,
            "compressed_bytes": compressed_bytes,
            "decompressed_bytes": decompressed_bytes,
            "compressed_bytes_complete": compressed_bytes_complete,
            "decompressed_bytes_complete": decompressed_bytes_complete,
            "json_parse_ms": json_parse_ms,
            "outcome": outcome,
            "error_class": error_class,
            "retry_after": retry_after,
            "transport_attempts": transport_attempts,
        }
        try:
            self.observer(event)
        except Exception:
            # Telemetry must never turn a valid public read into a failed scan.
            pass

    def _url(self, route_key: str, params: dict[str, Any] | None) -> str:
        if route_key not in self.routes:
            raise PublicDataTransportError(f"route is not allowlisted: {route_key}")
        query: dict[str, str] = {}
        for key, value in (params or {}).items():
            if not isinstance(key, str) or not key:
                raise PublicDataTransportError("query parameter names must be non-empty strings")
            if isinstance(value, bool):
                query[key] = "true" if value else "false"
            elif isinstance(value, (str, int)):
                query[key] = str(value)
            else:
                raise PublicDataTransportError(f"unsupported query parameter type: {key}")
        url = self.base_url + self.routes[route_key]
        if query:
            url += "?" + urlencode(sorted(query.items()))
        return url

    def get_json(self, route_key: str, params: dict[str, Any] | None = None) -> Any:
        started_ns = time.perf_counter_ns()
        started_at = datetime.now(timezone.utc).isoformat()
        status = None
        compressed_bytes = None
        decompressed_bytes = None
        compressed_bytes_complete = None
        decompressed_bytes_complete = None
        json_parse_ms = None
        retry_after = None
        transport_attempts = 0
        try:
            url = self._url(route_key, params)
            request = Request(
                url,
                method="GET",
                headers={
                    "Accept": "*/*",
                    "User-Agent": "curl/8.5.0",
                    "Accept-Encoding": "gzip",
                },
            )
            for attempt_index in range(self.max_transport_retries + 1):
                transport_attempts += 1
                try:
                    with self.opener(request, timeout=self.timeout_seconds) as response:
                        final = urlsplit(response.geturl())
                        if final.scheme != "https" or not final.hostname or final.netloc.lower() != self.netloc:
                            raise PublicDataTransportError("cross-origin or non-HTTPS redirect rejected")
                        status = getattr(response, "status", None)
                        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                        if content_type != "application/json":
                            raise PublicDataTransportError(f"expected application/json, received {content_type or 'no content type'}")
                        body, compressed_bytes, decompressed_bytes = _read_bounded_body(
                            response, self.max_response_bytes
                        )
                        compressed_bytes_complete = True
                        decompressed_bytes_complete = True
                    break
                except PublicDataTransportError:
                    raise
                except HTTPError as exc:
                    status = exc.code
                    headers = getattr(exc, "headers", None)
                    if headers is not None:
                        raw_retry_after = headers.get("Retry-After")
                        if raw_retry_after:
                            retry_after = " ".join(
                                "".join(char if char.isprintable() else " " for char in str(raw_retry_after)).split()
                            )[:160]
                    header_parts = []
                    if headers is not None:
                        for name in (
                            "Content-Type", "Server", "Via", "X-Cache",
                            "CF-Ray", "CF-Mitigated", "Retry-After", "X-Amz-Cf-Id",
                        ):
                            value = headers.get(name)
                            if value:
                                safe_value = "".join(
                                    char if char.isprintable() else " " for char in str(value)
                                )
                                header_parts.append(f"{name}={ ' '.join(safe_value.split())[:160] }")
                    try:
                        error_body = exc.read(513)
                    except OSError:
                        error_body = b""
                    body_excerpt = "".join(
                        char if char.isprintable() else " "
                        for char in error_body[:512].decode("utf-8", errors="replace")
                    )
                    body_excerpt = " ".join(body_excerpt.split())
                    if len(error_body) > 512:
                        body_excerpt += " [truncated]"
                    detail = f"HTTP {exc.code}: {exc.reason}"
                    if header_parts:
                        detail += "; headers=[" + ", ".join(header_parts) + "]"
                    if body_excerpt:
                        detail += f"; response={body_excerpt!r}"
                    raise PublicDataTransportError(
                        f"public market-data GET failed: {detail}"
                    ) from exc
                except (URLError, TimeoutError, OSError) as exc:
                    if (attempt_index < self.max_transport_retries
                            and self._is_retryable_transport_error(exc)):
                        time.sleep(min(0.25 * (2 ** attempt_index), 1.0))
                        continue
                    raise PublicDataTransportError(f"public market-data GET failed: {exc}") from exc

            parse_started = time.perf_counter_ns()
            try:
                result = json.loads(
                    body.decode("utf-8"), parse_float=self.json_parse_float
                )
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise PublicDataTransportError("market-data response is not valid UTF-8 JSON") from exc
            json_parse_ms = round((time.perf_counter_ns() - parse_started) / 1_000_000, 3)
        except Exception as exc:
            if isinstance(exc, PublicDataTransportError):
                if exc.compressed_bytes is not None:
                    compressed_bytes = exc.compressed_bytes
                if exc.decompressed_bytes is not None:
                    decompressed_bytes = exc.decompressed_bytes
                compressed_bytes_complete = exc.compressed_bytes_complete
                decompressed_bytes_complete = exc.decompressed_bytes_complete
            if status is None:
                status = getattr(exc, "code", None)
            self._emit_request_metrics(
                route_key=route_key, params=params, started_at=started_at,
                started_ns=started_ns, status=status,
                compressed_bytes=compressed_bytes, decompressed_bytes=decompressed_bytes,
                compressed_bytes_complete=compressed_bytes_complete,
                decompressed_bytes_complete=decompressed_bytes_complete,
                outcome="error", error_class=type(exc).__name__,
                retry_after=retry_after, json_parse_ms=json_parse_ms,
                transport_attempts=transport_attempts,
            )
            raise
        self._emit_request_metrics(
            route_key=route_key, params=params, started_at=started_at,
            started_ns=started_ns, status=status,
            compressed_bytes=compressed_bytes, decompressed_bytes=decompressed_bytes,
            compressed_bytes_complete=compressed_bytes_complete,
            decompressed_bytes_complete=decompressed_bytes_complete,
            outcome="success", retry_after=retry_after, json_parse_ms=json_parse_ms,
            transport_attempts=transport_attempts,
        )
        return result

    def get_instruments(self) -> Any:
        return self.get_json("instruments")

    def get_quotes(self, params: dict[str, Any]) -> Any:
        return self.get_json("quotes", params)

    def get_candles(self, params: dict[str, Any]) -> Any:
        return self.get_json("candles", params)
