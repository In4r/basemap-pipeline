import copy

import pytest

from basemap_pipeline.core import generate_basemap
from basemap_pipeline.geometry_document import (
    ConfidenceConfig,
    Polyline,
    PriorMatch,
    confidence_flags,
    prior_factor,
)
from basemap_pipeline.validate import validate_document

BBOX = (-73.070, 40.945, -73.060, 40.953)
CFG = ConfidenceConfig()  # tolerance 25 ft, floor 0.5, no-prior 0.6


def line(prior=None, p=0.9, length=100.0):
    return Polyline("curb", [(0.0, 0.0), (length, 0.0)], p, prior)


@pytest.fixture
def doc():
    return generate_basemap(BBOX, use_mock=True).document


def test_prior_factor_values():
    assert prior_factor(PriorMatch("s", 0.0), CFG) == 1.0
    assert prior_factor(PriorMatch("s", 12.5), CFG) == pytest.approx(0.75)
    assert prior_factor(PriorMatch("s", 25.0), CFG) == pytest.approx(0.5)
    assert prior_factor(PriorMatch(None, None), CFG) == 0.6


def test_score_is_probability_times_length_times_prior():
    out = generate_basemap(BBOX, polylines=[line(PriorMatch("s", 12.5), p=0.8, length=15.0)])
    conf = out.document["features"][0]["confidence"]
    assert conf["score"] == pytest.approx(0.8 * 0.5 * 0.75, abs=1e-4)
    assert conf["prior"] == {"exists": True, "segment_id": "s", "distance_ft": 12.5, "agreement": 0.75}


def test_flags():
    assert confidence_flags(0.9, 100, PriorMatch("s", 1.0), CFG) == []
    assert confidence_flags(0.5, 10, PriorMatch(None, None), CFG) == [
        "low_mask_probability", "short", "no_prior",
    ]
    assert confidence_flags(0.9, 100, PriorMatch("s", 20.0), CFG) == ["far_from_prior"]


def test_mock_document_is_v1_and_valid(doc):
    assert doc["confidence_method"]["name"] == "mean_probability_x_length_x_prior_v1"
    assert doc["generator"]["mock_priors"] is True
    assert validate_document(doc) == []
    assert any(f["confidence"]["prior"]["exists"] is False for f in doc["features"])


def test_no_priors_still_emits_valid_v0_document():
    d = generate_basemap(BBOX, polylines=[line()]).document
    assert d["confidence_method"]["name"] == "mean_probability_x_length_v0"
    assert "prior" not in d["features"][0]["confidence"]
    assert validate_document(d) == []


def test_real_priors_are_not_marked_mock():
    d = generate_basemap(BBOX, polylines=[line(PriorMatch("osm-1", 3.0))]).document
    assert d["generator"]["mock_priors"] is False
    assert validate_document(d) == []


def test_use_mock_priors_on_real_polylines():
    d = generate_basemap(BBOX, polylines=[line()], use_mock_priors=True).document
    assert d["generator"]["mock"] is False and d["generator"]["mock_priors"] is True
    with pytest.raises(ValueError):
        generate_basemap(BBOX, polylines=[line(PriorMatch("s", 1.0))], use_mock_priors=True)


def test_mixed_prior_presence_rejected():
    with pytest.raises(ValueError, match="every polyline"):
        generate_basemap(BBOX, polylines=[line(PriorMatch("s", 1.0)), line()])


def test_snap_tolerance_is_configurable_and_recorded():
    d = generate_basemap(BBOX, polylines=[line(PriorMatch("s", 20.0))], snap_tolerance_ft=40.0).document
    assert d["confidence_method"]["snap_tolerance_ft"] == 40.0
    assert d["features"][0]["confidence"]["prior"]["agreement"] == pytest.approx(0.75)


def test_prior_match_must_be_consistent():
    with pytest.raises(ValueError):
        PriorMatch("s", None)
    with pytest.raises(ValueError):
        PriorMatch(None, 3.0)
    with pytest.raises(ValueError):
        PriorMatch("s", -1.0)


def _problems(doc, mutate):
    bad = copy.deepcopy(doc)
    mutate(bad)
    return validate_document(bad)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["features"][0]["confidence"].pop("prior"),
        lambda d: d["features"][0]["confidence"].pop("flags"),
        lambda d: d["features"][0]["confidence"].update(score=0.01),  # inconsistent with inputs
        lambda d: d["features"][0]["confidence"]["prior"].update(agreement=0.1),
        lambda d: d["features"][0]["confidence"]["prior"].update(distance_ft=99.0, agreement=0.5),
        lambda d: d["features"][0]["confidence"]["prior"].update(segment_id=None),  # exists but no id
        lambda d: d["features"][4]["confidence"]["prior"].update(segment_id="x"),  # no prior but id
        lambda d: d["features"][0]["confidence"].update(flags=["bogus"]),
        lambda d: d["confidence_method"].pop("snap_tolerance_ft"),
        lambda d: d["generator"].pop("mock_priors"),
    ],
)
def test_malformed_v1_documents_fail(doc, mutate):
    assert _problems(doc, mutate) != []


def test_v0_document_may_not_carry_prior_fields():
    d = generate_basemap(BBOX, polylines=[line()]).document
    d["features"][0]["confidence"]["flags"] = []
    assert validate_document(d) != []
