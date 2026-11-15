from fastapi import FastAPI
from fastapi.testclient import TestClient

from cd.api.app import app


def _mounted() -> TestClient:
    # The way cd-server serves it (cd/server/app.py), minus OriginGuard.
    outer = FastAPI()
    outer.mount("/v1", app)
    return TestClient(outer, follow_redirects=False)


def test_trailing_slash_is_served_like_the_slashless_route():
    client = TestClient(app, follow_redirects=False)
    response = client.get("/version/")
    assert response.status_code == 200
    assert response.json() == client.get("/version").json()


def test_trailing_slash_under_the_v1_mount_is_served_not_redirected():
    # A 307 here would point at cd-server's own host (cd-infra#79 review),
    # which 403s callers that came through API Gateway.
    client = _mounted()
    response = client.get("/v1/version/")
    assert response.status_code == 200
    assert response.json() == client.get("/v1/version").json()


def test_repeated_trailing_slashes_are_stripped_too():
    assert _mounted().get("/v1/version//").status_code == 200


def test_mount_root_is_left_alone():
    # /v1/ has no slashless route; it stays cd.api's own 404, not a strip
    # down to the mount prefix itself.
    response = _mounted().get("/v1/")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")


def test_unknown_path_with_trailing_slash_is_still_a_404():
    response = _mounted().get("/v1/nope/")
    assert response.status_code == 404


def _app_with_slash_route() -> FastAPI:
    from cd.api import trailing_slash

    demo = FastAPI()

    @demo.get("/slashed/")
    def slashed() -> dict:
        return {"route": "slashed"}

    @demo.get("/plain")
    def plain() -> dict:
        return {"route": "plain"}

    trailing_slash.install(demo)
    return demo


def test_a_route_registered_with_a_trailing_slash_matches_exactly():
    # Stripping before routing would turn /slashed/ into /slashed, miss, and
    # (with Starlette's redirect_slashes on) 307 back to /slashed/ forever.
    response = TestClient(_app_with_slash_route(), follow_redirects=False).get(
        "/slashed/"
    )
    assert response.status_code == 200
    assert response.json() == {"route": "slashed"}


def test_a_slashless_miss_is_a_404_not_a_redirect():
    # redirect_slashes is off, so /slashed is never 307'd to /slashed/ (a
    # redirect built from cd-server's own Host, same problem as the strip).
    response = TestClient(_app_with_slash_route(), follow_redirects=False).get(
        "/slashed"
    )
    assert response.status_code == 404


def test_a_slash_miss_is_served_by_the_slashless_route():
    response = TestClient(_app_with_slash_route(), follow_redirects=False).get(
        "/plain/"
    )
    assert response.status_code == 200
    assert response.json() == {"route": "plain"}


def test_cd_api_never_redirects_slashes():
    assert app.router.redirect_slashes is False


def test_an_encoded_trailing_slash_is_not_stripped():
    # %2F decodes to "/" in scope["path"] but not in raw_path; stripping
    # would leave the two naming different paths, so it stays a 404.
    response = _mounted().get("/v1/version%2F")
    assert response.status_code == 404


def test_a_real_slash_after_an_encoded_one_is_not_stripped():
    # path ends "//" but raw_path only "%2F/": one real slash, two decoded.
    response = _mounted().get("/v1/version%2F/")
    assert response.status_code == 404


def test_error_logs_keep_the_path_the_caller_sent(monkeypatch, caplog):
    # The rewrite mustn't hide which callers use the trailing slash.
    def _boom(*args, **kwargs):
        raise RuntimeError("db exploded")

    monkeypatch.setattr("cd.api.routes.members.fetch_members", _boom)
    outer = FastAPI()
    outer.mount("/v1", app)
    client = TestClient(outer, raise_server_exceptions=False)
    with caplog.at_level("ERROR"):
        response = client.get("/v1/members/", params={"filter[state]": "ZZ"})

    assert response.status_code == 500
    assert "Unhandled exception for GET /v1/members/" in caplog.text


# The JSON:API routes behind API Gateway are what the rewrite exists for
# (cd-infra#79). These stop short of the database: each response comes from
# the members route itself, which is enough to show /members/ was routed.


def test_members_with_a_trailing_slash_reaches_the_members_route():
    response = _mounted().get("/v1/members/")
    # No filter[state]: the route's own 422, as a JSON:API document.
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/vnd.api+json")
    assert "filter[state]" in response.json()["errors"][0]["detail"]


def test_the_query_string_survives_the_rewrite():
    # filter[state] arrives (a missing one would be a different 422), and
    # the unsupported include param is still rejected by the route.
    response = _mounted().get(
        "/v1/members/", params={"filter[state]": "ZZ", "include": "terms"}
    )
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/vnd.api+json")
    assert "include" in response.json()["errors"][0]["detail"]


def test_a_nested_jsonapi_route_with_a_trailing_slash_is_served():
    # No filter[bill]: the votes route's own 422.
    response = _mounted().get("/v1/members/K000001/votes/")
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/vnd.api+json")


def test_a_wrong_method_on_a_slash_path_is_a_jsonapi_405():
    response = _mounted().post("/v1/members/")
    assert response.status_code == 405
    assert response.headers["content-type"].startswith("application/vnd.api+json")
    assert response.json()["errors"][0]["status"] == "405"


def test_a_slash_near_miss_under_members_is_a_jsonapi_404():
    response = _mounted().get("/v1/members/K000001/votez/")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/vnd.api+json")
