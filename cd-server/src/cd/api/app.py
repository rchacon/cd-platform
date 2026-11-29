from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from cd.api import db, jsonapi, trailing_slash
from cd.api.openapi import build_openapi
from cd.api.problem import problem_response
from cd.api.routes import bills, members, version
from cd.api.routes.version import read_version

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# cd-platform#46: this used to live only as hand-written prose in
# cd-website's api.astro, disconnected from the code it describes and
# with nothing forcing it to stay in sync. Living here instead means a
# PR that changes the error contract or a route's 404 behavior (in
# routes/) has to touch this same description, in the same diff.
DESCRIPTION = """\
REST API for `cd-lookup` (the WordPress plugin), replacing its GovTrack \
HTML scrape with a direct HTTP interface over `current_members`.

**Auth:** every request requires an `X-Api-Key` header. Enforced by API \
Gateway ahead of this application -- a missing or invalid key never \
reaches this code, so it isn't reflected in any route's documented \
responses below.

**Errors:** the one bespoke endpoint (`GET /version`) follows \
[RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) ("Problem Details \
for HTTP APIs") -- `Content-Type: application/problem+json`, body \
shaped `{"type", "title", "status", "detail", ...}`. The JSON:API \
endpoints (`GET /members`, `GET /members/{bioguide_id}`, \
`GET /members/{bioguide_id}/votes`, `GET /bills`) instead return a \
[JSON:API](https://jsonapi.org/format/#errors) error document -- \
`Content-Type: application/vnd.api+json`, body \
`{"errors": [{"status", "title", "detail", "source"?}]}`. Neither is \
ever a bespoke `{"error": "..."}` shape.\
"""

# cd-server mounts this app at /v1 (cd/server/app.py), and API Gateway's
# custom domain fronts it at this exact path, so it's what every documented
# example/client call should actually be made against.
PRODUCTION_SERVER_URL = "https://api.civicdog.com/v1"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Only runs when this app is served on its own (its tests). Starlette
    # never runs a mounted sub-app's lifespan, so under cd-server at /v1
    # cd-server's own lifespan opens and closes this pool instead.
    await db.connect()
    yield
    await db.close()


app = FastAPI(
    lifespan=lifespan,
    title="cd-api",
    version=read_version(),
    description=DESCRIPTION,
    servers=[{"url": PRODUCTION_SERVER_URL, "description": "Production"}],
)


def _openapi() -> dict:
    return build_openapi(app)


app.openapi = _openapi


# Registered on Starlette's base HTTPException, not FastAPI's subclass:
# Starlette's own router raises the base class directly for unmatched
# routes (404) and disallowed methods (405), which a handler registered
# only on the FastAPI subclass would never catch (a base-class instance
# doesn't match a subclass-keyed handler). FastAPI's HTTPException IS-A
# this base class, so app-raised HTTPExceptions still hit this handler too.
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    if jsonapi.is_jsonapi_path(request.scope):
        return JSONResponse(
            jsonapi.error_document(exc.status_code, exc.detail),
            status_code=exc.status_code,
            media_type=jsonapi.MEDIA_TYPE,
        )
    return problem_response(status=exc.status_code, detail=exc.detail)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    return problem_response(
        status=422,
        detail="Request parameters failed validation.",
        errors=exc.errors(),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    # The client only ever sees the generic detail below -- this is the
    # only place a DB failure, timeout, etc. leaves a trace at all
    # (CloudWatch in production, stderr locally), since nothing upstream logs.
    logger.exception(
        "Unhandled exception for %s %s",
        request.method,
        trailing_slash.logged_path(request),
    )
    return problem_response(status=500, detail="An unexpected error occurred.")


# /members/ answers like /members instead of 307-redirecting to cd-server's
# own host (see trailing_slash.py).
trailing_slash.install(app)

app.include_router(version.router)
app.include_router(members.jsonapi_router)
app.include_router(bills.router)
