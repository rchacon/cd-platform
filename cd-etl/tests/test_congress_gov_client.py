import importlib

import pytest
from pydantic import BaseModel

from cd.etl.clients import congress_gov


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, pages):
        # pages: list of payloads returned in order, one per .get() call
        self._pages = list(pages)
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        return _FakeResponse(self._pages.pop(0))


class Widget(BaseModel):
    name: str
    count: int


def test_api_get_includes_format_alongside_caller_params():
    session = _FakeSession([{"ok": True}])

    result = congress_gov.api_get(session, "https://api.congress.gov/v3/thing", {"foo": "bar"})

    assert result == {"ok": True}
    call = session.calls[0]
    assert call["params"]["foo"] == "bar"
    assert call["params"]["format"] == "json"


def test_api_get_sends_the_api_key_as_a_header_not_a_query_param():
    # Regression test: api_key previously traveled as a query param,
    # which meant it ended up embedded in the request URL -- and
    # requests.HTTPError's own string representation includes the full
    # URL, so any failed-request log line leaked the key in plaintext.
    session = _FakeSession([{"ok": True}])

    congress_gov.api_get(session, "https://api.congress.gov/v3/thing")

    call = session.calls[0]
    assert call["headers"] == {"X-Api-Key": congress_gov._congress_api_key()}
    assert "api_key" not in call["params"]
    assert "api_key" not in (call["url"] or "")


def test_congress_api_key_is_read_lazily_not_at_import_time(monkeypatch):
    # Regression test for cd-platform#79: every DAG file imports this
    # module transitively, so an import-time read broke dag-processor
    # (parses DAG files, never calls the Congress API itself) even
    # though CONGRESS_API_KEY was never set there. importlib.reload()
    # re-executes the module body -- if the read were still at import
    # time, this would raise KeyError instead of succeeding.
    monkeypatch.delenv("CONGRESS_API_KEY", raising=False)
    importlib.reload(congress_gov)

    with pytest.raises(KeyError):
        congress_gov._congress_api_key()

    monkeypatch.setenv("CONGRESS_API_KEY", "test-key")
    assert congress_gov._congress_api_key() == "test-key"


def test_api_get_model_validates_response_into_the_given_model():
    session = _FakeSession([{"name": "widget", "count": 3}])

    result = congress_gov.api_get_model(session, "https://api.congress.gov/v3/thing", Widget)

    assert result == Widget(name="widget", count=3)


def test_paginate_stops_on_short_page():
    session = _FakeSession([
        {"items": [{"id": 1}, {"id": 2}]},
    ])

    results = list(congress_gov.paginate(
        session, "https://api.congress.gov/v3/thing", {}, items_key="items", page_limit=3,
    ))

    assert results == [{"id": 1}, {"id": 2}]
    assert len(session.calls) == 1


def test_paginate_advances_offset_across_full_pages():
    session = _FakeSession([
        {"items": [{"id": 1}, {"id": 2}]},
        {"items": [{"id": 3}]},
    ])

    results = list(congress_gov.paginate(
        session, "https://api.congress.gov/v3/thing", {}, items_key="items", page_limit=2,
    ))

    assert [item["id"] for item in results] == [1, 2, 3]
    assert session.calls[0]["params"]["offset"] == 0
    assert session.calls[1]["params"]["offset"] == 2


def test_paginate_stops_on_empty_page():
    session = _FakeSession([{"items": []}])

    results = list(congress_gov.paginate(
        session, "https://api.congress.gov/v3/thing", {}, items_key="items", page_limit=250,
    ))

    assert results == []
    assert len(session.calls) == 1


# --- download_document -------------------------------------------------------

XML_BODY = b'<?xml version="1.0"?>\n<bill><section>Sec. 1.</section></bill>\n'
DOC_URL = "https://www.congress.gov/119/bills/hr1/BILLS-119hr1enr.xml"


class _FakeStreamResponse:
    def __init__(self, body, headers=None, status_error=None):
        self._body = body
        self.headers = {"Content-Type": "application/xml", **(headers or {})}
        self._status_error = status_error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self._status_error:
            raise self._status_error

    def iter_content(self, chunk_size):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]


class _FakeStreamSession:
    def __init__(self, response):
        self._response = response
        self.calls = []

    def get(self, url, headers=None, timeout=None, stream=False, params=None):
        self.calls.append({"url": url, "headers": headers, "timeout": timeout, "stream": stream})
        return self._response


def test_download_document_returns_the_exact_bytes():
    session = _FakeStreamSession(_FakeStreamResponse(XML_BODY))

    assert congress_gov.download_document(session, DOC_URL) == XML_BODY


def test_download_document_streams_with_a_timeout_and_never_sends_the_api_key():
    # The document host isn't api.congress.gov; the key must not leak to it.
    session = _FakeStreamSession(_FakeStreamResponse(XML_BODY))

    congress_gov.download_document(session, DOC_URL)

    call = session.calls[0]
    assert call["stream"] is True
    assert call["timeout"] == congress_gov.DOCUMENT_TIMEOUT
    assert "X-Api-Key" not in call["headers"]
    assert call["headers"]["User-Agent"].startswith("cd-platform-etl")


def test_download_document_rejects_a_declared_oversize_body_before_reading():
    response = _FakeStreamResponse(XML_BODY, headers={"Content-Length": "1000"})

    with pytest.raises(congress_gov.DocumentDownloadError, match="cap"):
        congress_gov.download_document(_FakeStreamSession(response), DOC_URL, max_bytes=999)


def test_download_document_enforces_the_cap_while_streaming():
    # No Content-Length (chunked transfer), so only the running count catches it.
    response = _FakeStreamResponse(b"x" * (200 * 1024))

    with pytest.raises(congress_gov.DocumentDownloadError, match="cap"):
        congress_gov.download_document(_FakeStreamSession(response), DOC_URL, max_bytes=100 * 1024)


@pytest.mark.parametrize(
    "body, content_type",
    [
        (b"<html><body>Checking your browser</body></html>", "text/html; charset=utf-8"),
        (b"  <!DOCTYPE html><html></html>", "application/xml"),
        (b"<HTML><body>challenge</body></HTML>", "application/octet-stream"),
    ],
)
def test_download_document_rejects_html_pages(body, content_type):
    response = _FakeStreamResponse(body, headers={"Content-Type": content_type})

    with pytest.raises(congress_gov.DocumentDownloadError, match="HTML|html"):
        congress_gov.download_document(_FakeStreamSession(response), DOC_URL)


def test_download_document_enforces_the_overall_deadline(monkeypatch):
    ticks = iter([0.0, 0.0, congress_gov.DOCUMENT_DEADLINE_SECONDS + 1])
    monkeypatch.setattr(congress_gov.time, "monotonic", lambda: next(ticks))
    response = _FakeStreamResponse(b"x" * (3 * 65536))

    with pytest.raises(congress_gov.DocumentDownloadError, match="longer than"):
        congress_gov.download_document(_FakeStreamSession(response), DOC_URL)


def test_download_document_propagates_http_errors():
    import requests

    response = _FakeStreamResponse(b"", status_error=requests.HTTPError("404 Not Found"))

    with pytest.raises(requests.HTTPError):
        congress_gov.download_document(_FakeStreamSession(response), DOC_URL)
