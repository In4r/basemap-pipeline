"""Build and write geometry documents (v0).

A geometry document holds vectorized road features in a local projected CRS
(U.S. survey feet), each with a basic confidence. See docs/geometry-document.md.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np

import basemap_pipeline
from basemap_pipeline.core import BBox

SCHEMA_VERSION = "0"
CONFIDENCE_METHOD_V0 = "mean_probability_x_length_v0"
CONFIDENCE_METHOD_V1 = "mean_probability_x_length_x_prior_v1"
CONFIDENCE_METHOD = CONFIDENCE_METHOD_V0  # kept for older imports
DEFAULT_MIN_FULL_CONFIDENCE_LENGTH_FT = 30.0
FEATURE_CLASSES = ("lane_line", "crosswalk_edge", "curb", "median")

Coord = tuple[float, float]


@dataclass
class PriorMatch:
    """What fusion found for one detection: the snapped road segment, if any.

    `segment_id` and `distance_ft` are both None when no prior road is within the
    snapping tolerance. `distance_ft` is the distance from the detection to the
    snapped centerline, in feet.
    """

    segment_id: str | None
    distance_ft: float | None

    def __post_init__(self) -> None:
        if (self.segment_id is None) != (self.distance_ft is None):
            raise ValueError("segment_id and distance_ft must both be set or both be None")
        if self.distance_ft is not None and self.distance_ft < 0:
            raise ValueError("distance_ft must be >= 0")


@dataclass
class Polyline:
    """One vectorized feature, in the local projected CRS (US survey feet).

    `prior` is fusion's result for this feature. Leave it None on every polyline to
    emit a Week 4 (v0) confidence; set it on every polyline for prior-agreement (v1).
    """

    cls: str
    coords: list[Coord]
    mean_mask_probability: float
    prior: PriorMatch | None = None


@dataclass(frozen=True)
class ConfidenceConfig:
    """Tunable numbers behind the confidence score. All are recorded in the document."""

    min_full_confidence_length_ft: float = DEFAULT_MIN_FULL_CONFIDENCE_LENGTH_FT
    snap_tolerance_ft: float = 25.0  # keep equal to the fusion module's snapping tolerance
    min_prior_factor: float = 0.5  # prior factor of a match right at the tolerance
    no_prior_factor: float = 0.6  # prior factor when no prior road is nearby
    low_probability: float = 0.6  # below this mean probability, flag low_mask_probability
    far_fraction: float = 0.75  # distance / tolerance at or above this flags far_from_prior

    def __post_init__(self) -> None:
        if self.min_full_confidence_length_ft <= 0 or self.snap_tolerance_ft <= 0:
            raise ValueError("length scale and snap tolerance must be > 0")
        if not (0.0 < self.min_prior_factor <= 1.0 and 0.0 < self.no_prior_factor <= 1.0):
            raise ValueError("prior factors must be in (0, 1]")


def line_length(coords: Sequence[Coord]) -> float:
    return sum(math.dist(a, b) for a, b in pairwise(coords))


def confidence_score(
    mean_probability: float,
    length_ft: float,
    min_full_confidence_length_ft: float = DEFAULT_MIN_FULL_CONFIDENCE_LENGTH_FT,
) -> float:
    """score = mean mask probability x min(1, length / min_full_confidence_length_ft).

    Short fragments (despiked leftovers, dash pieces) are scaled down; features at
    least `min_full_confidence_length_ft` long keep their mask probability.
    """
    if min_full_confidence_length_ft <= 0:
        raise ValueError("min_full_confidence_length_ft must be > 0")
    p = min(1.0, max(0.0, mean_probability))
    return round(p * min(1.0, length_ft / min_full_confidence_length_ft), 4)


def length_factor(length_ft: float, min_full_confidence_length_ft: float) -> float:
    return min(1.0, length_ft / min_full_confidence_length_ft)


def prior_factor(prior: PriorMatch, cfg: ConfidenceConfig) -> float:
    """Agreement with the prior road network, from `min_prior_factor` up to 1.

    - no prior road nearby:  `no_prior_factor` (a soft penalty: the road may simply be
      missing from OSM/Overture, so absence is not proof the detection is wrong)
    - snapped at distance d: 1 - (1 - min_prior_factor) x min(1, d / snap_tolerance_ft)
      so 1.0 on the centerline, falling linearly to `min_prior_factor` at the tolerance.
    """
    if prior.distance_ft is None:
        return cfg.no_prior_factor
    frac = min(1.0, prior.distance_ft / cfg.snap_tolerance_ft)
    return 1.0 - (1.0 - cfg.min_prior_factor) * frac


def confidence_flags(
    mean_probability: float, length_ft: float, prior: PriorMatch, cfg: ConfidenceConfig
) -> list[str]:
    """Plain-language reasons a score is lowered. Empty list means nothing stood out."""
    flags = []
    if mean_probability < cfg.low_probability:
        flags.append("low_mask_probability")
    if length_ft < cfg.min_full_confidence_length_ft:
        flags.append("short")
    if prior.distance_ft is None:
        flags.append("no_prior")
    elif prior.distance_ft / cfg.snap_tolerance_ft >= cfg.far_fraction:
        flags.append("far_from_prior")
    return flags


def mean_mask_probability(
    prob: np.ndarray,
    origin_xy: Coord,
    pixel_size_ft: float,
    coords: Sequence[Coord],
) -> float:
    """Mean of a class probability raster sampled along a polyline.

    Assumes a north-up raster: `origin_xy` is the (x, y) of the top-left corner in
    the same CRS as `coords`, and rows increase southward. Samples every half pixel;
    samples outside the raster are ignored.
    """
    step = pixel_size_ft / 2.0
    samples: list[float] = []
    height, width = prob.shape
    for (x0, y0), (x1, y1) in pairwise(coords):
        n = max(1, int(math.dist((x0, y0), (x1, y1)) / step))
        for i in range(n + 1):
            t = i / n
            x, y = x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
            col = int((x - origin_xy[0]) // pixel_size_ft)
            row = int((origin_xy[1] - y) // pixel_size_ft)
            if 0 <= row < height and 0 <= col < width:
                samples.append(float(prob[row, col]))
    if not samples:
        raise ValueError("polyline lies entirely outside the probability raster")
    return float(np.mean(samples))


def build_document(
    bbox: BBox,
    polylines: Sequence[Polyline],
    *,
    epsg: int,
    crs_name: str,
    mock: bool,
    min_full_confidence_length_ft: float = DEFAULT_MIN_FULL_CONFIDENCE_LENGTH_FT,
    config: ConfidenceConfig | None = None,
    mock_priors: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    with_priors = any(p.prior is not None for p in polylines)
    if with_priors and any(p.prior is None for p in polylines):
        raise ValueError("either every polyline has a prior match or none does")
    cfg = config or ConfidenceConfig(min_full_confidence_length_ft=min_full_confidence_length_ft)
    digest = hashlib.sha1(
        json.dumps([list(bbox), [(p.cls, p.coords) for p in polylines]]).encode()
    ).hexdigest()[:8]
    features = []
    for i, poly in enumerate(polylines, start=1):
        if poly.cls not in FEATURE_CLASSES:
            raise ValueError(f"unknown feature class {poly.cls!r}; expected {FEATURE_CLASSES}")
        length = round(line_length(poly.coords), 3)
        if poly.prior is None:
            confidence: dict[str, Any] = {
                "score": confidence_score(
                    poly.mean_mask_probability, length, cfg.min_full_confidence_length_ft
                ),
                "mean_mask_probability": round(poly.mean_mask_probability, 4),
                "length_ft": length,
            }
        else:
            p = min(1.0, max(0.0, poly.mean_mask_probability))
            lf = length_factor(length, cfg.min_full_confidence_length_ft)
            pf = prior_factor(poly.prior, cfg)
            confidence = {
                "score": round(p * lf * pf, 4),
                "mean_mask_probability": round(poly.mean_mask_probability, 4),
                "length_ft": length,
                "prior": {
                    "exists": poly.prior.segment_id is not None,
                    "segment_id": poly.prior.segment_id,
                    "distance_ft": (
                        None if poly.prior.distance_ft is None else round(poly.prior.distance_ft, 3)
                    ),
                    "agreement": round(pf, 4),
                },
                "flags": confidence_flags(poly.mean_mask_probability, length, poly.prior, cfg),
            }
        features.append(
            {
                "id": f"{poly.cls}-{i:04d}",
                "class": poly.cls,
                "geometry": {"type": "LineString", "coordinates": [list(c) for c in poly.coords]},
                "length_ft": length,
                "confidence": confidence,
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": f"{now:%Y%m%dT%H%M%SZ}-{digest}",
        "generated_at": now.isoformat(timespec="seconds"),
        "generator": {
            "name": "basemap-pipeline",
            "version": basemap_pipeline.__version__,
            "mock": mock,
            **({"mock_priors": mock_priors} if with_priors else {}),
        },
        "bbox": bbox._asdict(),
        "crs": {"epsg": epsg, "name": crs_name, "units": "us-survey-foot"},
        "confidence_method": (
            {
                "name": CONFIDENCE_METHOD_V1,
                "min_full_confidence_length_ft": cfg.min_full_confidence_length_ft,
                "snap_tolerance_ft": cfg.snap_tolerance_ft,
                "min_prior_factor": cfg.min_prior_factor,
                "no_prior_factor": cfg.no_prior_factor,
            }
            if with_priors
            else {
                "name": CONFIDENCE_METHOD_V0,
                "min_full_confidence_length_ft": cfg.min_full_confidence_length_ft,
            }
        ),
        "features": features,
    }


def write_document(document: dict[str, Any], out_dir: str | Path) -> Path:
    """Write `<out_dir>/geometry_<run_id>.json` and return the path."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"geometry_{document['run_id']}.json"
    path.write_text(json.dumps(document, indent=2) + "\n")
    return path
