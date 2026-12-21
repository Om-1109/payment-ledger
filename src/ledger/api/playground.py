"""The browser playground: a guided demo of the API for people who don't use curl.

Static HTML + one JS file + one CSS file, shipped inside the package
(``ledger/static/``), no build step. The page calls the ordinary /v1 API from
the same origin (so no CORS) with the demo merchant's key: it is a client
like curl, not a "demo mode" in the API (ADR 0008).

Public like /health: no auth, no rate limit, no database, no Redis. Kept out
of the OpenAPI schema, which documents the API, not this page.

Why a router factory: the key comes from ``Settings``, so the page is
rendered once when the app is built. A missing static file then fails at
start-up (the deploy's health check), not on a visitor's first click.
"""

import html
from importlib.resources import files

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, Response

from ledger.config import Settings

KEY_SLOT = "@@DEMO_API_KEY@@"

# No inline script or style is allowed, so even if something got into the
# page, it couldn't run. connect-src 'self': the page can only call this API.
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _static(name: str) -> str:
    return (files("ledger") / "static" / name).read_text(encoding="utf-8")


def render_page(settings: Settings) -> str:
    template = _static("playground.html")
    if template.count(KEY_SLOT) != 1:
        raise RuntimeError(f"playground.html must contain {KEY_SLOT} exactly once")
    key = settings.demo_api_key.get_secret_value() if settings.demo_api_key else ""
    # Escaped: the key sits in an HTML attribute.
    return template.replace(KEY_SLOT, html.escape(key, quote=True))


def make_router(settings: Settings) -> APIRouter:
    page = render_page(settings)
    script = _static("playground.js")
    style = _static("playground.css")

    router = APIRouter(include_in_schema=False)

    # HTML: no-store, so a rotated key never stays in a browser cache.
    # JS/CSS: no-cache, i.e. revalidate, so a deploy shows up immediately.
    @router.get("/playground")
    @router.head("/playground")
    def playground() -> HTMLResponse:
        return HTMLResponse(page, headers={**SECURITY_HEADERS, "Cache-Control": "no-store"})

    @router.get("/playground/app.js")
    @router.head("/playground/app.js")
    def playground_js() -> Response:
        return Response(
            script,
            media_type="text/javascript; charset=utf-8",
            headers={**SECURITY_HEADERS, "Cache-Control": "no-cache"},
        )

    @router.get("/playground/app.css")
    @router.head("/playground/app.css")
    def playground_css() -> Response:
        return Response(
            style,
            media_type="text/css; charset=utf-8",
            headers={**SECURITY_HEADERS, "Cache-Control": "no-cache"},
        )

    return router
