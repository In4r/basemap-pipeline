# Geometry API (GEO-W5/6-2)

Send a bounding box, get back a geometry document: classified, confidence-scored road
features in a local projected CRS (US survey feet). The document format is described in
[geometry-document.md](geometry-document.md); this page covers the HTTP side.

## Status, read this first

| Piece | State |
|---|---|
| Endpoint, validation, error handling, OpenAPI docs | Done and tested (78 tests, plus a live-server smoke test in CI) |
| **Real pipeline behind the endpoint** | **Not wired in.** Without `"mock": true` the API answers `501 pipeline_not_available`. See "Wiring in the real pipeline" |
| CAD editor import | **Not tested** (I have no access to the editor). Contract and checklist below for the platform subteam |
| Schema | Still **my assumption** of the v0 spec (never saw the original); see "Schema status" |
| Authentication, rate limiting, CORS | Not included. Run it behind the platform's gateway |

## Run it

```bash
pip install -e ".[api]"                 # or ".[dev]", which includes it
BASEMAP_ALLOW_MOCK=1 basemap-api        # serves on http://127.0.0.1:8000
```

Or in Docker (the image's default is still the CLI):

```bash
docker build -t basemap-pipeline .
docker run -p 8000:8000 -e HOST=0.0.0.0 -e BASEMAP_ALLOW_MOCK=1 \
  --entrypoint basemap-api basemap-pipeline
```

Interactive docs are served at `/docs` (Swagger) and the machine-readable spec at
`/openapi.json`.

| Environment variable | Default | Meaning |
|---|---|---|
| `HOST`, `PORT` | `127.0.0.1`, `8000` | Where `basemap-api` listens |
| `BASEMAP_ALLOW_MOCK` | off | Let clients send `"mock": true`. Leave **off** in production so hand-made geometry can never be served as real |
| `BASEMAP_MAX_BBOX_DEG` | `0.05` | Largest allowed bbox side in degrees (about 5.5 km north-south). My guess; set it from what the pipeline can process |

## Endpoints

### `POST /v1/geometry`

```bash
curl -X POST http://127.0.0.1:8000/v1/geometry \
  -H 'content-type: application/json' \
  -d '{"bbox": {"min_lon": -73.070, "min_lat": 40.945, "max_lon": -73.060, "max_lat": 40.953},
       "mock": true}'
```

| Field | Type | Default | Notes |
|---|---|---|---|
| `bbox` | object | required | `min_lon`, `min_lat`, `max_lon`, `max_lat`: WGS84 degrees. `min` must be less than `max`. Crossing the antimeridian is not supported |
| `epsg` | integer | `2263` | Local projected CRS of the output. Must be in US survey feet. 2263 is Long Island; use the State Plane zone for your area |
| `snap_tolerance_ft` | number > 0 | `25` | Prior snapping tolerance used in the confidence score; keep equal to the fusion setting |
| `mock` | boolean | `false` | Hand-made vectors and priors. Development only; the server must allow it |

**200:** the geometry document (JSON, schema in `GET /v1/schema`). The header `X-Run-Id`
repeats `run_id`. Documents built from mock data say so: `generator.mock` and
`generator.mock_priors` are `true`.

### `GET /v1/schema`

The JSON Schema every document is validated against before it is returned. Import code
can validate with it too.

### `GET /v1/health`

`{"status": "ok", "version": ..., "pipeline_integrated": false, "mock_allowed": ..., "max_bbox_degrees": ...}`.
`pipeline_integrated` tells the platform whether real output is possible yet.

## Errors

One envelope for every error. `code` is stable and meant for programs; `message` is for
people; `details` is extra data or null.

```json
{"error": {"code": "bbox_too_large", "message": "Bounding box must be at most 0.05 degrees on each side.",
           "details": {"width_degrees": 1.0, "height_degrees": 0.008, "max_degrees": 0.05}}}
```

| HTTP | `code` | When | What the client should do |
|---|---|---|---|
| 422 | `invalid_request` | Body is not JSON, a field is missing, mistyped, out of range, NaN or unknown. `details` lists `{field, message}` | Fix the request |
| 422 | `invalid_bbox` | `min` is not less than `max` | Fix the bbox |
| 422 | `bbox_too_large` | A side exceeds the limit. `details` has the sizes | Ask for a smaller area or split it |
| 422 | `invalid_crs` | Unknown EPSG code, or not in US survey feet | Use a State Plane (ftUS) code |
| 403 | `mock_disabled` | `mock: true` but the server does not allow it | Drop `mock`, or enable it in a dev deployment |
| 501 | `pipeline_not_available` | Real pipeline not wired in yet | Not retryable until it is |
| 500 | `output_validation_failed` | The generated document failed schema validation. It is never returned | Report it; this is a bug |
| 500 | `internal_error` | Anything unexpected. No internal details are exposed | Report it; the server log has the traceback |

Order of checks: request shape, bbox, size, CRS, mock permission, then generation.

## Importing into the CAD editor: contract for the platform subteam

I could not test the editor. This is what the document guarantees, so the importer can be
written and checked against it.

- **Coordinates:** each point is `[x, y]` = `[easting, northing]` in the CRS named by
  `crs.epsg` (default EPSG:2263, NAD83 / New York Long Island). Units are **US survey feet**
  (1 ft = 1200/3937 m, about 0.3048006 m), not international feet and not metres.
  Values are large (for example `1241305.2, 286403.7`), so check the editor does not lose
  precision. There is no Z.
- **Geometry:** every feature is an open `LineString` with at least 2 points. No polygons.
- **Classes:** `lane_line`, `crosswalk_edge`, `curb`, `median`. Map each to an editor layer
  or object type.
- **IDs:** `features[].id` (like `lane_line-0001`) is unique inside one document but
  **not stable across runs**. Key imported objects on `run_id` plus `id`.
- **Confidence:** `confidence.score` is 0 to 1; `confidence.flags` says why it is low
  (`low_mask_probability`, `short`, `no_prior`, `far_from_prior`). Keep at least `score` and
  `flags` as object attributes so editors can sort or filter by them. `length_ft` is the
  polyline length in feet.
- **Metadata:** `run_id`, `generated_at`, `bbox` (WGS84), `crs`, `generator` and
  `confidence_method` describe the run. Keep `generator.mock` visible: a document with
  `mock: true` must not be treated as real output.

**Checklist to verify an import** (these are the ticket's scale, position and classification checks):

1. Request the mock document for `-73.070 40.945 -73.060 40.953` and import it. Expect 7 objects.
2. **Scale:** `lane_line-0001` runs from `[1241305.223, 286403.675]` to `[1241851.46, 286403.675]`;
   the editor should measure **546.24 ft** (`length_ft` is 546.237). `curb-0005` should
   measure 2458.24 ft.
3. **Position:** the objects should lie over Port Jefferson, NY. If they land far away or
   off by a constant offset, the importer assumed the wrong CRS or units. Confirm with the
   editor's own EPSG:2263 definition.
4. **Classification:** counts by class should be 3 `lane_line`, 1 `crosswalk_edge`,
   2 `curb`, 1 `median`.
5. **IDs and confidence:** all 7 ids present and unique; `lane_line-0001` has score 0.9118.
6. **Round trip:** export from the editor and compare coordinates (tolerance 0.01 ft).

The mock geometry is a made-up layout inside the bbox, not real roads, so only check
numbers and classes against it, not alignment with real streets.

## Wiring in the real pipeline

`generate_basemap()` in `src/basemap_pipeline/core.py` is the single seam. Today, with no
`polylines` and no `use_mock`, it raises `NotImplementedError`, which the API turns into 501.
To go live:

1. In that branch, run imagery fetch, model, vectorization (Sriya) and prior fusion, and
   build `Polyline(cls, coords, mean_mask_probability, prior=PriorMatch(segment_id, distance_ft))`
   for every feature, in the local CRS in US survey feet.
2. Pass them on as `polylines`, which already does the confidence scoring, validation and
   document building.
3. Set `PIPELINE_INTEGRATED = True` in `core.py` so `/v1/health` reports it.
4. Set `BASEMAP_MAX_BBOX_DEG` from what the pipeline can process in a request, and leave
   `BASEMAP_ALLOW_MOCK` off.

The call is synchronous. If a real run takes more than a few seconds, add a job queue
(submit, poll) rather than holding the request open; that was out of scope here.

## Schema status

The schema in `src/basemap_pipeline/schema/geometry_document_v0.schema.json` covers the four
classes above with confidence (v0 and prior-agreement v1), ids, CRS and metadata, and CI
rejects any document that does not match. It is **my assumption of v0**, built from the
ticket text. Two things need a person to confirm before the client handoff:

1. **The class list.** The ticket says "all supported object classes"; I only know the four
   named in Sriya's Week 4 ticket. If the model supports more, add them to `FEATURE_CLASSES`
   in `geometry_document.py` and to the `class` enum in the schema. A test fails if the two lists
   differ.
2. **Field names against the team's real v0 spec**, and against what the CAD importer expects.

## CI

CI now also runs `scripts/api_smoke_test.sh`: it starts the real server, requests a mock
document, validates it with `validate-geometry`, and checks that an inverted bbox, an
oversized bbox and a real-pipeline request get 422, 422 and 501. `tests/test_api.py` covers
the error envelope and all error codes, that the response matches what `generate_basemap`
emits (ids, classes, confidence, CRS and coordinates), and the OpenAPI document.
