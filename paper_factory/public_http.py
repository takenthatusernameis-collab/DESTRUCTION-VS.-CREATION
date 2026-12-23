"""HTTPS-only JSON GET transport for explicitly configured public market data.

There are intentionally no POST/PUT/PATCH/DELETE methods, authentication
headers, private endpoints or order endpoints in this client.
"""
from __future__ import annotations

import gzip
import io
import json
import re
import zlib
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class PublicDataTransportError(RuntimeError):
    """Raised when a public market-data request fails validation or transport."""


class PublicResponseSizeLimitError(PublicDataTransportError):
    """Raised when a public response exceeds its compressed or expanded size cap."""


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _default_opener(request: Request, timeout: int):
    # Reject redirects before following them; post-response checks would be too late.
    return build_opener(_RejectRedirects()).open(request, timeout=timeout)


def _read_bounded_body(response: Any, max_bytes: int) -> bytes:
    """Read identity/gzip JSON bodies with compressed and expanded size bounds."""
    encoded = response.read(max_bytes + 1)
    if len(encoded) > max_bytes:
        raise PublicResponseSizeLimitError("compressed market-data response exceeds configured size limit")

    content_encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if content_encoding in ("", "identity"):
        return encoded
    if content_encoding != "gzip":
        raise PublicDataTransportError(
            f"unsupported market-data content encoding: {content_encoding}"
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
                        "decompressed market-data response exceeds configured size limit"
                    )
                chunks.append(chunk)
    except PublicDataTransportError:
        raise
    except (OSError, EOFError, zlib.error) as exc:
        raise PublicDataTransportError(
            "market-data response advertises gzip but contains an invalid gzip stream"
        ) from exc
    return b"".join(chunks)


class PublicJsonClient:
    def __init__(
        self,
        *,
        base_url: str,
        routes: dict[str, str],
        timeout_seconds: int = 10,
        max_response_bytes: int = 2_000_000,
        opener: Callable | None = None,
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
        self.base_url = f"https://{parsed.netloc}"
        self.host = parsed.hostname.lower()
        self.netloc = parsed.netloc.lower()
        self.routes = dict(routes)
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self.opener = opener or _default_opener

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
        try:
            with self.opener(request, timeout=self.timeout_seconds) as response:
                final = urlsplit(response.geturl())
                if final.scheme != "https" or not final.hostname or final.netloc.lower() != self.netloc:
                    raise PublicDataTransportError("cross-origin or non-HTTPS redirect rejected")
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type != "application/json":
                    raise PublicDataTransportError(f"expected application/json, received {content_type or 'no content type'}")
                body = _read_bounded_body(response, self.max_response_bytes)
        except PublicDataTransportError:
            raise
        except HTTPError as exc:
            # Keep diagnostics useful while bounding untrusted gateway output.
            headers = getattr(exc, "headers", None)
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
            raise PublicDataTransportError(f"public market-data GET failed: {exc}") from exc
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PublicDataTransportError("market-data response is not valid UTF-8 JSON") from exc

    def get_instruments(self) -> Any:
        return self.get_json("instruments")

    def get_quotes(self, params: dict[str, Any]) -> Any:
        return self.get_json("quotes", params)

    def get_candles(self, params: dict[str, Any]) -> Any:
        return self.get_json("candles", params)
