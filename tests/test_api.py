import pytest
from fastapi.testclient import TestClient

from basemap_pipeline.api import app
from basemap_pipeline.core import generate_basemap
from basemap_pipeline.validate import validate_document

BBOX = {"min_lon": -73.070, "min_lat": 40.945, "max_lon": -73.060, "max_lat": 40.953}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("BASEMAP_ALLOW_MOCK", "1")
    monkeypatch.delenv("BASEMAP_MAX_BBOX_DEG", raising=False)
    return TestClient(app, raise_server_exceptions=False)


def post(client, **overrides):
    body = {"bbox": BBOX, "mock": True, **overrides}
    return client.post("/v1/geometry", json=body)


def assert_error(resp, status, code):
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    assert body["error"]["message"]
    return body["error"]


def test_health(client):
    body = client.get("/v1/health").json()
    assert body["status"] == "ok"
    assert body["pipeline_integrated"] is False
    assert body["mock_allowed"] is True


def test_schema_endpoint_serves_the_validation_schema(client):
    assert client.get("/v1/schema").json()["properties"]["schema_version"] == {"const": "0"}


def test_mock_request_returns_a_valid_document(client):
    resp = post(client)
    assert resp.status_code == 200
    doc = resp.json()
    assert validate_document(doc) == []
    assert doc["generator"]["mock"] is True
    assert resp.headers["x-run-id"] == doc["run_id"]
    assert doc["bbox"] == BBOX


def test_response_preserves_what_the_pipeline_emits(client):
    """Ids, classes, confidence, CRS and coordinates must survive the HTTP round trip unchanged."""
    over_http = post(client).json()
    direct = generate_basemap(tuple(BBOX.values()), use_mock=True).document
    for key in ("schema_version", "bbox", "crs", "confidence_method", "generator", "features"):
        assert over_http[key] == direct[key], key


def test_epsg_and_tolerance_are_passed_through(client):
    doc = post(client, snap_tolerance_ft=40.0).json()
    assert doc["confidence_method"]["snap_tolerance_ft"] == 40.0
    assert doc["crs"]["epsg"] == 2263


def test_mock_refused_when_server_does_not_allow_it(client, monkeypatch):
    monkeypatch.delenv("BASEMAP_ALLOW_MOCK")
    assert_error(post(client), 403, "mock_disabled")


def test_real_pipeline_not_available_yet(client):
    err = assert_error(post(client, mock=False), 501, "pipeline_not_available")
    assert "not wired" in err["message"]


@pytest.mark.parametrize(
    "bbox",
    [
        {**BBOX, "min_lon": -73.05, "max_lon": -73.07},  # min > max
        {**BBOX, "min_lat": 40.953},  # min == max
    ],
)
def test_inverted_bbox_rejected(client, bbox):
    assert_error(post(client, bbox=bbox), 422, "invalid_bbox")


def test_bbox_too_large_rejected_with_numbers(client):
    big = {**BBOX, "min_lon": -74.0, "max_lon": -73.0}
    err = assert_error(post(client, bbox=big), 422, "bbox_too_large")
    assert err["details"]["max_degrees"] == 0.05
    assert err["details"]["width_degrees"] == 1.0


def test_bbox_limit_is_configurable(client, monkeypatch):
    monkeypatch.setenv("BASEMAP_MAX_BBOX_DEG", "0.001")
    assert_error(post(client), 422, "bbox_too_large")


@pytest.mark.parametrize("epsg, code", [(32618, "invalid_crs"), (999999, "invalid_crs")])
def test_bad_crs_rejected(client, epsg, code):
    assert_error(post(client, epsg=epsg), 422, code)


@pytest.mark.parametrize(
    "body",
    [
        {},  # no bbox
        {"bbox": {**BBOX, "min_lon": 999}},  # out of range
        {"bbox": {**BBOX, "min_lon": "west"}},  # wrong type
        {"bbox": {"min_lon": -73.07}},  # missing fields
        {"bbox": BBOX, "extra": 1},  # unknown field
        {"bbox": BBOX, "snap_tolerance_ft": -5},
        {"bbox": BBOX, "mock": "maybe"},
    ],
)
def test_malformed_requests_get_a_clear_422(client, body):
    err = assert_error(client.post("/v1/geometry", json=body), 422, "invalid_request")
    assert err["details"] and all({"field", "message"} <= set(d) for d in err["details"])


def test_non_json_body_is_a_422_not_a_crash(client):
    resp = client.post("/v1/geometry", content=b"not json", headers={"content-type": "application/json"})
    assert_error(resp, 422, "invalid_request")


def test_nan_and_infinity_are_rejected(client):
    resp = client.post(
        "/v1/geometry",
        content=b'{"bbox": {"min_lon": NaN, "min_lat": 1, "max_lon": 2, "max_lat": 3}}',
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 422


def test_unexpected_failure_is_a_clean_500_without_leaking_details(client, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr("basemap_pipeline.api.generate_basemap", boom)
    resp = post(client)
    assert_error(resp, 500, "internal_error")
    assert "secret" not in resp.text


def test_invalid_output_is_never_returned(client, monkeypatch):
    from basemap_pipeline.core import DocumentValidationError

    def bad(*_a, **_k):
        raise DocumentValidationError("features/x: bad")

    monkeypatch.setattr("basemap_pipeline.api.generate_basemap", bad)
    resp = post(client)
    assert_error(resp, 500, "output_validation_failed")
    assert "features/x" not in resp.text


def test_wrong_method_and_unknown_path(client):
    assert client.get("/v1/geometry").status_code == 405
    assert client.get("/v1/nope").status_code == 404


def test_openapi_document_describes_the_endpoint(client):
    spec = client.get("/openapi.json").json()
    assert "/v1/geometry" in spec["paths"]
    assert {"403", "422", "500", "501"} <= set(spec["paths"]["/v1/geometry"]["post"]["responses"])
