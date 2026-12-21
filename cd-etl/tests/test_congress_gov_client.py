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


class _FakeRaw:
    # urllib3.HTTPResponse.read1: whatever one read produced, b"" at EOF.
    def __init__(self, body, block):
        self._blocks = [body[i:i + block] for i in range(0, len(body), block)]

    def read1(self, amt=None, decode_content=None):
        return self._blocks.pop(0) if self._blocks else b""


class _FakeStreamResponse:
    def __init__(self, body, headers=None, status_error=None, block=65536):
        self.raw = _FakeRaw(body, block)
        self.headers = {"Content-Type": "application/xml", **(headers or {})}
        self._status_error = status_error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self._status_error:
            raise self._status_error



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
        # Slipped past the old blocklist:
        (b"\xef\xbb\xbf<!DOCTYPE html><html></html>", "application/xml"),
        (b"<!-- cdn --><html><body>challenge</body></html>", "application/xml"),
        (b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"></html>', "application/xml"),
        (b"", "application/xml"),
    ],
)
def test_download_document_rejects_non_xml_bodies(body, content_type):
    response = _FakeStreamResponse(body, headers={"Content-Type": content_type})

    with pytest.raises(congress_gov.DocumentDownloadError, match="instead of XML|not an XML"):
        congress_gov.download_document(_FakeStreamSession(response), DOC_URL)


@pytest.mark.parametrize(
    "body",
    [
        XML_BODY,
        b"\xef\xbb\xbf" + XML_BODY,
        b"\r\n" + XML_BODY,
        # A real GPO Formatted XML opening (stylesheet PI + DOCTYPE).
        b'<?xml version="1.0"?>\n<?xml-stylesheet type="text/xsl" href="billres.xsl"?>\n'
        b'<!DOCTYPE bill PUBLIC "-//US Congress//DTDs/bill.dtd//EN" "bill.dtd">\n<bill></bill>',
    ],
)
def test_download_document_accepts_xml_documents(body):
    response = _FakeStreamResponse(body)

    assert congress_gov.download_document(_FakeStreamSession(response), DOC_URL) == body


def test_download_document_enforces_the_overall_deadline(monkeypatch):
    # deadline set, first read checked at t=0, second read checked past it.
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


def test_download_document_deadline_stops_a_real_trickling_server(monkeypatch):
    # Regression test: with iter_content(64 KiB), a server sending one byte
    # every 50 ms never completed a block, so the deadline check never ran
    # and the download lasted as long as the server kept trickling (each
    # byte resets the per-read timeout). A real socket, not a fake, since
    # the bug lived in requests/urllib3's read semantics.
    import threading
    import time as real_time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import requests

    class Trickle(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.end_headers()
            try:
                for _ in range(200):  # ~10 s if nothing stops it
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    real_time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Trickle)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(congress_gov, "DOCUMENT_DEADLINE_SECONDS", 0.5)
    try:
        started = real_time.monotonic()
        with pytest.raises(congress_gov.DocumentDownloadError, match="longer than"):
            congress_gov.download_document(
                requests.Session(), f"http://127.0.0.1:{server.server_port}/BILLS-119hr1enr.xml",
            )
        assert real_time.monotonic() - started < 3
    finally:
        server.shutdown()
        server.server_close()


def test_document_download_error_is_a_request_exception():
    # One `except requests.RequestException` in sync_bill covers every
    # download failure, ours and requests' own.
    import requests

    assert issubclass(congress_gov.DocumentDownloadError, requests.RequestException)


def test_download_document_wraps_a_connection_dropped_mid_body():
    # Regression test: reading via raw.read1 bypasses requests' wrapping, so
    # a server that declares a Content-Length and then closes early raised
    # urllib3's ProtocolError, which isn't a requests.RequestException and
    # would escape sync_bill's handler. Real socket, since the behaviour
    # lives in urllib3.
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import requests

    class CutOff(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", "100000")
            self.end_headers()
            self.wfile.write(XML_BODY)
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), CutOff)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(requests.RequestException) as excinfo:
            congress_gov.download_document(
                requests.Session(), f"http://127.0.0.1:{server.server_port}/BILLS-119hr1enr.xml",
            )
        assert isinstance(excinfo.value, congress_gov.DocumentDownloadError)
        assert "ProtocolError" in str(excinfo.value)
    finally:
        server.shutdown()
        server.server_close()
