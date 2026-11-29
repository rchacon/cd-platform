"""Serve a trailing-slash path the same as its slashless route.

Starlette's default for a trailing-slash miss (`/members/`) is a 307 to the
slashless URL, built from the request's own Host and scheme. Behind API
Gateway's HTTP_PROXY integration those are cd-server's
(`http://server.civicdog.com`, since the ALB terminates TLS and uvicorn
doesn't trust forwarded headers), so the redirect sent keyed callers of
`api.civicdog.com/v1/members/` to a host that 403s them without the
X-Origin-Verify header API Gateway adds. Rewriting the path in-process
answers the request directly instead, with no redirect to get wrong.

The rewrite only happens when the path as sent matches no route, the same
condition Starlette's redirect fires on, so a route registered with a
trailing slash still matches exactly. `install()` also turns that redirect
off: with both on, a request this middleware stripped and that still missed
would be 307'd back to the slash path and stripped again, forever.

The mount root (`/v1/`) is left alone: it has no slashless route to map to
(see cd-infra's root integration).
"""

from __future__ import annotations

from fastapi import FastAPI
from starlette._utils import get_route_path
from starlette.routing import Match, Router
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

# Where the path as the caller sent it is kept after a rewrite, so error
# logs can still tell which callers use the trailing slash.
ORIGINAL_PATH_KEY = "cd.api.original_path"


def logged_path(request: Request) -> str:
    """The request's path as the caller sent it, for logs."""
    return request.scope.get(ORIGINAL_PATH_KEY) or request.url.path


class StripTrailingSlash:
    def __init__(self, app: ASGIApp, router: Router) -> None:
        self.app = app
        self.router = router

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            # get_route_path strips the /v1 mount prefix (root_path), the
            # same path Starlette's router matches against.
            route_path = get_route_path(scope)
            if (
                route_path.endswith("/")
                and route_path.rstrip("/")
                and self._slashes_are_literal(scope)
                and not self._matches(scope)
            ):
                scope = dict(scope)
                scope[ORIGINAL_PATH_KEY] = scope["path"]
                scope["path"] = scope["path"].rstrip("/")
                if scope.get("raw_path") is not None:
                    scope["raw_path"] = scope["raw_path"].rstrip(b"/")
        await self.app(scope, receive, send)

    @staticmethod
    def _slashes_are_literal(scope: Scope) -> bool:
        # path is percent-decoded, raw_path isn't: a trailing %2F decodes to
        # "/" in path but stays "%2F" in raw_path, so stripping both would
        # leave them naming different paths. Only rewrite when raw_path ends
        # in as many real slashes as path does; an encoded one stays a 404.
        raw_path = scope.get("raw_path")
        if raw_path is None:
            return True
        path = scope["path"]
        count = len(path) - len(path.rstrip("/"))
        return raw_path.endswith(b"/" * count)

    def _matches(self, scope: Scope) -> bool:
        # PARTIAL (path matches, method doesn't) counts: that request is
        # owed its 405, not a rewrite onto some other route.
        return any(
            route.matches(scope)[0] != Match.NONE for route in self.router.routes
        )


def install(app: FastAPI) -> None:
    app.router.redirect_slashes = False
    app.add_middleware(StripTrailingSlash, router=app.router)
