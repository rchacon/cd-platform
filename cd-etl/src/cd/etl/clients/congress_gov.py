from __future__ import annotations

import os
import time
from collections.abc import Iterator
from typing import Any, TypeVar

import requests
import urllib3
from pydantic import BaseModel

ModelT = TypeVar("ModelT", bound=BaseModel)


def _congress_api_key() -> str:
    # Read lazily, on every actual call, rather than once at module
    # import time -- every DAG file imports this module transitively, so
    # an import-time read couples "can this module even be imported" to
    # "is CONGRESS_API_KEY configured," which broke dag-processor (which
    # parses DAG files but never calls the Congress API itself under
    # cd-infra's ECS decomposition, cd-infra#41) even though it never
    # needed the key at all (cd-platform#79). Only the code path that
    # actually makes a request pays this cost, and only fails here, not
    # at parse time.
    return os.environ["CONGRESS_API_KEY"]


def api_get(
    session: requests.Session, url: str, params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # api_key travels as a header, not a query param -- requests embeds
    # the full request URL (query string included) in an HTTPError's own
    # message, so a query-param key would leak into any log line or
    # Airflow task traceback that stringifies a failed request. Verified
    # live that api.congress.gov accepts X-Api-Key the same as api_key.
    response = session.get(
        url,
        params={**(params or {}), "format": "json"},
        headers={"X-Api-Key": _congress_api_key()},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def api_get_model(
    session: requests.Session,
    url: str,
    model: type[ModelT],
    params: dict[str, Any] | None = None,
) -> ModelT:
    # Validates the raw response into `model` in one step, so a
    # malformed/missing field raises one clear pydantic ValidationError
    # right here at the API boundary, instead of an obscure
    # KeyError/TypeError several functions later. Schema-agnostic on
    # purpose -- callers supply whichever model matches the endpoint
    # they're calling; this module doesn't know about any DAG's
    # specific response shapes.
    return model.model_validate(api_get(session, url, params))


def paginate(
    session: requests.Session,
    url: str,
    params: dict[str, Any],
    items_key: str,
    page_limit: int,
) -> Iterator[dict[str, Any]]:
    # Pages through a Congress.gov list endpoint's limit/offset
    # pagination, yielding each page's raw items until a short page
    # signals the end. Returns raw dicts rather than parsed models --
    # callers validate each item into whatever model fits their
    # endpoint's item shape.
    offset = 0
    while True:
        page = api_get(session, url, {**params, "limit": page_limit, "offset": offset})
        items = page.get(items_key, [])
        if not items:
            return

        yield from items

        if len(items) < page_limit:
            return
        offset += page_limit


# Measured max is 9.4 MB of XML (119-s-1071, cd-platform#202); the cap
# leaves ~3x headroom while keeping one pathological document from
# ballooning a task's memory. sync_bill runs on house_votes_etl's
# on-demand path too, so a slow host can't be allowed to hang it either.
MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
DOCUMENT_TIMEOUT = (10, 60)  # connect, read -- per socket read, not total
# ...so a host trickling bytes could still run long; this caps the whole
# download, counted from before the request (so it also covers the
# response headers and any retries). Checked after every socket read, so
# the worst case is this plus one read timeout. Measured downloads took
# at most 0.45 s.
DOCUMENT_DEADLINE_SECONDS = 120

# congress.gov's document host sits behind bot protection that's likelier
# to block python-requests' default UA. Same identifying UA senate_gov.py
# and the PR 0 measurement script send.
DOCUMENT_HEADERS = {
    "User-Agent": "cd-platform-etl (+https://github.com/rchacon/cd-platform)",
}


class DocumentDownloadError(requests.RequestException):
    """A text document couldn't be downloaded as usable XML.

    Raised for a response that arrived but isn't the document: over the
    size cap, slower than the overall deadline, not XML (e.g. a bot
    challenge page served with 200), or cut off mid-body (the connection
    dropped, the read timed out, or the body didn't decompress). A
    RequestException subclass so a caller needs only one
    ``except requests.RequestException`` to cover every way a download
    fails, including the requests exceptions it raises as-is:

    - ``HTTPError``: a non-retried 4xx (e.g. 404)
    - ``RetryError``: a 429/5xx still failing after the session's retries
    - ``ConnectTimeout`` / ``ReadTimeout`` / ``ConnectionError``: network
    """


def download_document(
    session: requests.Session, url: str, max_bytes: int = MAX_DOCUMENT_BYTES,
) -> bytes:
    """Download one text document (e.g. a version's Formatted XML) as raw bytes.

    These live on www.congress.gov, not api.congress.gov, and don't count
    against the API key's hourly limit -- so the key is deliberately NOT
    sent: it has no business going to another host. Streams the body so
    the size cap is enforced as bytes arrive, not after an unbounded
    read. Returns the bytes exactly as served, since bill_texts.text_sha256
    is a hash of them.
    """
    deadline = time.monotonic() + DOCUMENT_DEADLINE_SECONDS
    with session.get(
        url, headers=DOCUMENT_HEADERS, timeout=DOCUMENT_TIMEOUT, stream=True,
    ) as response:
        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "")
        if "html" in content_type.lower():
            raise DocumentDownloadError(f"{url}: got {content_type} instead of XML")

        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise DocumentDownloadError(f"{url}: {declared} bytes exceeds the {max_bytes}-byte cap")

        # read1, not iter_content: iter_content(n) keeps reading until it
        # has a full n-byte block, so a host trickling bytes never hands
        # back control and the deadline check never runs. read1 returns
        # whatever one socket read produced (decompressed, like
        # iter_content), so the check runs after every read.
        body = bytearray()
        while True:
            if time.monotonic() > deadline:
                raise DocumentDownloadError(
                    f"{url}: took longer than {DOCUMENT_DEADLINE_SECONDS}s"
                )
            try:
                block = response.raw.read1(1 << 16, decode_content=True)
            except urllib3.exceptions.HTTPError as exc:
                # Reading raw skips requests' own wrapping, so urllib3's
                # mid-body errors (ProtocolError for a dropped connection,
                # ReadTimeoutError, DecodeError, SSLError) would otherwise
                # escape a caller's `except requests.RequestException`.
                raise DocumentDownloadError(
                    f"{url}: body read failed: {type(exc).__name__}: {exc}"
                ) from exc
            if not block:
                break
            body.extend(block)
            if len(body) > max_bytes:
                raise DocumentDownloadError(f"{url}: exceeds the {max_bytes}-byte cap")

    # A bot-challenge page can also arrive labelled as XML or octet-stream,
    # so check the bytes themselves: an allowlist (must open with an XML
    # declaration, as every GPO Formatted XML file does) rather than a
    # blocklist of HTML openings, which a BOM, a leading comment or an
    # XHTML <?xml?> prolog would slip past. The <html check catches that
    # last case.
    head = body[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if not head.startswith(b"<?xml") or b"<html" in head:
        raise DocumentDownloadError(f"{url}: not an XML document (got {bytes(head[:40])!r})")
    return bytes(body)
