"""Home Assistant's shared HTTP client for the Kumo Cloud REST API."""

from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.util.ssl import SSL_ALPN_HTTP11_HTTP2

if TYPE_CHECKING:
    import httpx


def cloud_http_client(hass: HomeAssistant) -> httpx.AsyncClient:
    """The shared HTTP/2 client, typed as the httpx client pykumo2 expects.

    Home Assistant 2026.11 replaced httpx with httpx2 and aliases the httpx module
    to httpx2 at startup, so at runtime this is the same class (and the same
    exceptions) pykumo2 imports. Only type checkers see two packages.
    """
    # httpx2.AsyncClient from 2026.11; unused-ignore covers older type stubs.
    client: httpx.AsyncClient = get_async_client(hass, alpn_protocols=SSL_ALPN_HTTP11_HTTP2)  # type: ignore[assignment, unused-ignore]
    return client
