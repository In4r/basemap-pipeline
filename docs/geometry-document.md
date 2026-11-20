# Geometry document emitter (GEO-W4-2)

`generate_basemap(bbox, ...)` returns a **geometry document**: vectorized road
features in a local projected CRS (U.S. survey feet), each with a confidence.
Every document is checked against a JSON Schema before it is returned or written,
and CI fails the build if emitted output is malformed.

## Read this first: the schema is my assumption

I did not have the team's geometry-document v0 spec when I built this. The schema
in `src/basemap_pipeline/schema/geometry_document_v0.schema.json` is **my guess**
from the W4 ticket (object types, CRS, confidence fields). Before relying on it,
compare it with the real spec and edit that one JSON file. Everything else reads
it from there; the document builder in `geometry_document.py` is the only other
place that needs to follow any field changes.

Things most likely to differ from the real spec: feature class names, the shape of
`confidence`, the `crs` block, and whether features are GeoJSON-style.

## What it emits

```json
{
  "schema_version": "0",
  "run_id": "20261029T065004Z-92c2e610",
  "generated_at": "2026-10-29T06:50:04+00:00",
  "generator": {"name": "basemap-pipeline", "version": "0.1.0", "mock": true, "mock_priors": true},
  "bbox": {"min_lon": -73.07, "min_lat": 40.945, "max_lon": -73.06, "max_lat": 40.953},
  "crs": {"epsg": 2263, "name": "NAD83 / New York Long Island (ftUS)", "units": "us-survey-foot"},
  "confidence_method": {"name": "mean_probability_x_length_x_prior_v1", "min_full_confidence_length_ft": 30.0,
                        "snap_tolerance_ft": 25.0, "min_prior_factor": 0.5, "no_prior_factor": 0.6},
  "features": [
    {"id": "lane_line-0001", "class": "lane_line", "length_ft": 546.2,
     "geometry": {"type": "LineString", "coordinates": [[x, y], [x, y]]},
     "confidence": {"score": 0.9118, "mean_mask_probability": 0.94, "length_ft": 546.2,
                    "prior": {"exists": true, "segment_id": "mock-seg-1", "distance_ft": 1.5, "agreement": 0.97},
                    "flags": []}}
  ]
}
```

Classes: `lane_line`, `crosswalk_edge`, `curb`, `median` (from Sriya's ticket).
Coordinates are `[x, y]` in the CRS given by `crs.epsg`. `generator.mock` is `true`
when the vectors were hand-made, so mock output can never be mistaken for real.

## Using it

```python
from basemap_pipeline import generate_basemap
from basemap_pipeline.geometry_document import Polyline

# Sriya's vectorizer output plugs in here: polylines already in the local CRS (ftUS)
lines = [Polyline("curb", [(x1, y1), (x2, y2)], mean_mask_probability=0.9)]
result = generate_basemap(bbox, polylines=lines, epsg=2263, out_dir="data/outputs/geometry")
result.document      # the dict
result.output_path   # the file, if out_dir was given
```

- Until the vectorizer lands, `use_mock=True` (CLI: `--mock`) uses hand-made vectors.
  With neither `polylines` nor `use_mock`, it raises `NotImplementedError` rather than
  silently emitting nothing.
- `epsg` defaults to 2263 (Long Island, for the Port Jefferson test bbox). Pick the
  State Plane zone in US survey feet for your area. A CRS in metres is rejected.
  This does not call the Week 2 coordinate module; vectors must already be in the
  local CRS when they arrive.
- If the vectorizer gives you a probability raster rather than a per-line number,
  `geometry_document.mean_mask_probability(prob, origin_xy, pixel_size_ft, coords)`
  samples it along a line (north-up raster assumed).

## How confidence is computed (Week 5: prior agreement)

Each feature gets three factors multiplied together:

```
score = mean_mask_probability x length_factor x prior_factor
```

| Term | Definition | What a low value means |
|---|---|---|
| `mean_mask_probability` | Mean model probability along the line, 0 to 1 | The model was unsure; look at shadows, faded paint, occlusion |
| `length_factor` | `min(1, length_ft / 30)` | A short fragment: a despiked leftover or a single dash, so unreliable alone |
| `prior_factor` | see below, from 0.5 to 1 | The detection sits far from the OSM/Overture road it was snapped to, or no road was found nearby |

**Prior factor.** `PriorMatch(segment_id, distance_ft)` comes from fusion (Sriya's
module), where `distance_ft` is the distance from the detection to the snapped
centerline.

- Prior found: `1 - 0.5 x min(1, distance_ft / snap_tolerance_ft)`. That is 1.0 on the
  centerline, falling linearly to 0.5 at the tolerance.
- No prior road within tolerance: `no_prior_factor`, default **0.6**. This is a soft
  penalty on purpose: the road may simply be missing from OSM/Overture, so no prior is
  weaker evidence against the detection than a prior that disagrees.

**What a low score means.** Read the `flags` list, which says which terms pulled the
score down: `low_mask_probability` (below 0.6), `short` (under 30 ft), `no_prior`,
`far_from_prior` (distance at least 75% of the tolerance). A score under about 0.5 with
`no_prior` is the one to review first: low model confidence and no supporting road.
A good-looking score with `no_prior` can be a real road missing from the prior data.

Every number is stored so the formula can change later without losing inputs:
`confidence.prior` holds `exists`, `segment_id`, `distance_ft` and `agreement`, and
`confidence_method` records the length scale, snap tolerance, floor and no-prior factor.
Set the tolerance to the same value fusion uses (`snap_tolerance_ft=`, default 25).

**Choices of mine, not tuned:** 30 ft, 25 ft, the 0.5 floor, the 0.6 no-prior factor
and the flag thresholds. One caveat: distance to the centerline is a blunt measure.
Curbs sit tens of feet from the centerline by design, so a single tolerance can
under-score a correct curb on a wide road. If that shows up in Ronith's error analysis,
the fix is a per-class expected offset, not a bigger tolerance.

**Backward compatible.** If no polyline carries a prior, the document uses the Week 4
method (`mean_probability_x_length_v0`) and has no prior fields. A document either has
priors on every feature or on none.

**Switching from mock to real priors.** Set `Polyline.prior = PriorMatch(segment_id,
distance_ft)` on every polyline from the fusion output and call `generate_basemap`
without `use_mock`. `generator.mock_priors` is then `false`. For real vectors with no
fusion yet, `use_mock_priors=True` attaches hand-made matches and records
`mock_priors: true`.

## Validation and CI

```bash
validate-geometry data/outputs/geometry/*.json    # exit code 1 if anything fails
```

Beyond the JSON Schema it checks: bbox ordering, unique feature ids, finite
coordinates, that `length_ft` matches the geometry within 1%, and that every stored
`score` and `prior.agreement` can be recomputed from its own inputs (so a score cannot
drift from the formula). A matched prior farther than the snap tolerance also fails. CI generates a
mock document and validates it, and `tests/test_geometry_document.py` and
`tests/test_prior_confidence.py` confirm that about twenty kinds of malformed documents
are rejected.

## Storing and fetching emitted documents

Documents live in `data/outputs/geometry/`, versioned with DVC like the rest of
`data/` (see `docs/storage.md` for one-time credential setup).

**Publish** (validates first, so a bad file never reaches the bucket):

```bash
generate-basemap --out-dir data/outputs/geometry ...   # or your own call
bash scripts/publish_outputs.sh
git add data/outputs.dvc data/.gitignore && git commit -m "outputs: <what changed>"
git tag outputs-v1        # optional, for a version worth returning to
git push --follow-tags
```

**Fetch** (anyone on the team):

```bash
git pull
dvc pull data/outputs.dvc
ls data/outputs/geometry/
```

**Fetch an older set:** `git checkout outputs-v1 -- data/outputs.dvc && dvc pull data/outputs.dvc`.

## Status

| Piece | State |
|---|---|
| Emitter, v0 and prior-agreement (v1) confidence, schema validation, CI step | Done; 51 tests pass; ruff and mypy clean |
| Publish and fetch through DVC | Tested against a local remote (publish, then fresh clone and `dvc pull`) |
| Cloud bucket | Not created yet (same blocker as `docs/storage.md`) |
| Match to the real v0 spec | **Not checked: spec not available to me** |
| Real vectors and real priors | Not integrated; mock only until Sriya's modules land |
| Unmatched priors (roads with no detection) | Not in the document yet; fusion flags them, and this ticket scores detections only |
