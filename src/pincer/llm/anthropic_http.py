"""The HTTP client of an Anthropic-wire endpoint that reads its key from `X-Api-Key` (a gateway or proxy)."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx2
from anthropic import DefaultAsyncHttpxClient

# Ports of the schemes an Anthropic-wire endpoint is reached by, for comparing origins
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, int | None]:
    """Scheme, host and port of a URL, the scheme's default port filled in."""
    parts = urlsplit(url)  # lower-cases the scheme and the host
    return parts.scheme, parts.hostname or "", parts.port or _DEFAULT_PORTS.get(parts.scheme)


def key_header_client(base_url: str) -> httpx2.AsyncClient:
    """The SDK's own default HTTP client (timeouts, limits, redirects, proxies) plus a request hook that sends the
    key as `X-Api-Key` to the endpoint's origin and to no other.

    The hook runs on every hop of a redirect. The SDK's `Authorization: Bearer <key>` becomes `X-Api-Key: <key>`;
    where a hop has left the endpoint's origin the header is dropped (the HTTP layer drops `Authorization` there
    by itself, but copies any other header, so the key would follow the redirect to the other host).
    """
    # Spelled as the request URLs the hook sees are: an internationalised host is punycode there
    origin = _origin(str(httpx2.URL(base_url)))

    async def send_key_as_x_api_key(request: httpx2.Request) -> None:
        if _origin(str(request.url)) != origin:
            request.headers.pop("X-Api-Key", None)
            return
        bearer = request.headers.pop("Authorization", None)
        if bearer is not None:
            request.headers["X-Api-Key"] = bearer.removeprefix("Bearer ")

    return DefaultAsyncHttpxClient(event_hooks={"request": [send_key_as_x_api_key]})
