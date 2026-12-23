"""Early request filter for pages opened by the browser pool."""

from urllib.parse import urlparse

from app.core.constants import BLOCKED_RESOURCE_TYPES
from app.core.url_validator import ip_is_blocked
from app.services.egress_proxy import resolve_host


def make_ssrf_route_handler(allowed_ips: set[str]):
    """Build a Playwright route handler that filters requests early.

    Drops heavy resource types and hosts outside the original allow-set before
    a connection is attempted. It is not the security boundary: Playwright does
    not route redirects or WebSockets, and Chromium would resolve the name
    again. `EgressProxy` is what decides where a connection may go.
    """
    allowed = set(allowed_ips or set())

    async def handler(route):
        try:
            # Resource-type performance filter still applies
            if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
                await route.abort()
                return

            req_url = route.request.url
            try:
                parsed = urlparse(req_url)
            except Exception:
                await route.abort("blockedbyclient")
                return

            scheme = (parsed.scheme or "").lower()
            if scheme not in ("http", "https"):
                # data:, blob:, ws:, etc. — let Playwright handle defaults
                await route.continue_()
                return

            host = parsed.hostname
            if not host:
                await route.abort("blockedbyclient")
                return

            try:
                addresses = await resolve_host(host, parsed.port or (443 if scheme == "https" else 80))
            except OSError:
                await route.abort("blockedbyclient")
                return

            for ip in addresses:
                if ip_is_blocked(ip) or (allowed and ip not in allowed):
                    await route.abort("blockedbyclient")
                    return

            await route.continue_()
        except Exception:
            # Fail closed
            try:
                await route.abort("blockedbyclient")
            except Exception:
                pass

    return handler
