"""Region check (P4-34): it may ask for a review and may do nothing else."""

import cv2
import numpy as np
import pytest

from src.local_pipeline import LocalPipeline, LocalPipelineSettings, Outcome
from src.dog_detector import DogGate, GateSettings
from src.local_detector import LocalSettings
from src.region_check import (
    RegionChecker, RegionModel, dark_fraction, fit_model, regions_from_settings, zooms_for,
)
from src.staging import contact_sheet, event_sheet, PendingEvent
from tests.test_dog_detector import FakeBackend
from tests.test_local_detector import FakeDetector
from tests.test_local_pipeline import DOG


def settings(tmp_path, enabled=True, camera="Living Room"):
    return {"detector": {"regions": {"enabled": enabled, "cameras": {camera: [
        {"name": "couch", "view": [0.5, 0.5, 1.0, 1.0], "model": str(tmp_path / "m.npz")}]}}}}


def scene(dog=False):
    """A bright room; with `dog`, a dark shape lying on the couch at the lower right."""
    img = np.full((100, 200, 3), 220, np.uint8)
    if dog:
        img[60:95, 110:190] = 5
    return img


def frame(path, dog=False):
    cv2.imwrite(str(path), scene(dog))
    return path


def embed(image):
    """Stand-in for DINOv2: overall brightness in two dimensions."""
    b = float(image.mean()) / 255
    return np.array([b, 1 - b])


def couch_checker(tmp_path, camera="Living Room"):
    """A couch region on `camera` whose model flags a dark seat and passes an empty one."""
    c = RegionChecker.from_settings(settings(tmp_path, camera=camera), embed)
    RegionModel(np.array([0.5, 0.5]), np.array([-1.0, 1.0]), np.linspace(-0.5, -0.3, 20),
                np.zeros(20), 1.5).save(tmp_path / "m.npz")
    return c


@pytest.fixture
def checker(tmp_path):
    return couch_checker(tmp_path)


def pipeline(checker, gate_script=([],), score=(0.10, False)):
    return LocalPipeline(DogGate(GateSettings(), FakeBackend(list(gate_script))),
                         FakeDetector([score], LocalSettings(enabled=True)), LocalPipelineSettings(), checker)


def test_disabled_by_default(tmp_path):
    assert regions_from_settings({}) == []
    assert RegionChecker.from_settings(settings(tmp_path, enabled=False), embed) is None
    assert zooms_for(settings(tmp_path, enabled=False), "living-room") == []


def test_flag_turns_a_discard_into_a_review(checker, tmp_path):
    r = pipeline(checker).classify([frame(tmp_path / "f.jpg", dog=True)], camera_id="living-room")
    assert r.outcome is Outcome.REVIEW and "couch region score" in r.reason
    assert r.to_dict()["region"]["flagged"] is True


def test_empty_region_is_still_discarded(checker, tmp_path):
    r = pipeline(checker).classify([frame(tmp_path / "f.jpg")], camera_id="living-room")
    assert r.outcome is Outcome.NO_ANIMAL and r.region.flagged is False


def test_other_cameras_are_untouched(checker, tmp_path):
    f = frame(tmp_path / "f.jpg", dog=True)
    for cam in ("backyard", None):
        r = pipeline(checker).classify([f], camera_id=cam)
        assert r.outcome is Outcome.NO_ANIMAL and r.region is None and "region" not in r.to_dict()
    assert checker.counts["checked"] == 0


def test_a_hit_can_never_create_or_remove_a_sighting(checker, tmp_path):
    """The check is consulted only for events about to be discarded."""
    f = frame(tmp_path / "f.jpg", dog=True)
    assert pipeline(checker, [DOG], (0.42, True)).classify([f], camera_id="living-room").outcome is Outcome.WINSTON
    assert pipeline(checker, [DOG], (0.05, True)).classify([f], camera_id="living-room").outcome is Outcome.REVIEW
    assert checker.counts["checked"] == 0


def test_a_broken_check_sends_the_event_to_review(checker, tmp_path):
    (tmp_path / "m.npz").unlink()
    r = pipeline(checker).classify([frame(tmp_path / "f.jpg")], camera_id="living-room")
    assert r.outcome is Outcome.REVIEW and "check failed" in r.reason
    assert checker.counts["errors"] == 1


def test_only_the_middle_frame_is_scored(checker, tmp_path):
    """The measured operating point is for one frame; best-of-all would move it."""
    fs = [frame(tmp_path / f"f{i}.jpg", dog=(i != 2)) for i in range(4)]
    assert checker.check("living-room", fs).flagged is False


def test_dark_fraction_is_relative_to_the_scene_light(tmp_path):
    region = regions_from_settings(settings(tmp_path))[0]
    bright = np.full((50, 50, 3), 200, np.uint8)
    bright[:25] = 10
    assert dark_fraction(region, bright) == pytest.approx(0.5, abs=0.03)
    assert dark_fraction(region, (bright * 0.2).astype(np.uint8)) == pytest.approx(0.5, abs=0.03)
    assert dark_fraction(region, np.full((50, 50, 3), 12, np.uint8)) == 0.0


@pytest.mark.parametrize("view", [[0.5, 0, 0.2, 1], [0, 0, 1.2, 1], [0, 0, 1]])
def test_bad_boxes_are_refused(view):
    with pytest.raises(ValueError):
        regions_from_settings({"detector": {"regions": {"enabled": True, "cameras": {
            "a": [{"name": "x", "view": view}]}}}})


def test_fit_catches_a_clear_signal_and_round_trips(tmp_path):
    rng = np.random.default_rng(0)
    y = np.array(([True] * 5 + [False] * 20) * 3)
    g = np.repeat([0, 1, 2], 25)
    x = rng.normal(0, 0.1, (75, 4)) + np.where(y[:, None], 1.0, 0.0) * np.array([1, 0, 0, 0])
    dark = np.where(y, 0.6, 0.0) + rng.uniform(0, 0.1, 75)
    model, hit = fit_model(x, dark, y, g)
    assert hit[y].all() and hit[~y].mean() <= 0.2
    model.save(tmp_path / "sub" / "m.npz")
    again = RegionModel.load(tmp_path / "sub" / "m.npz")
    assert again.score(x[0], dark[0]) == model.score(x[0], dark[0]) > again.threshold


def test_held_out_hits_never_come_from_a_probe_that_saw_that_visit():
    """ADR-020: frames from one nap are near-duplicates, so each visit is graded by a
    probe fitted without it. Here only a visit's own feature marks its occupied
    frames: a probe that had seen the visit catches all 15, one that had not
    catches about as many as its 10% false-alarm rate."""
    rng = np.random.default_rng(0)
    y = np.array(([True] * 5 + [False] * 20) * 3)
    g = np.repeat([0, 1, 2], 25)
    x = rng.normal(0, 0.1, (75, 3))
    x[y, g[y]] += 1.0
    _, hit = fit_model(x, np.zeros(75), y, g)
    assert hit[y].sum() <= 3


def test_fit_needs_more_than_one_visit():
    with pytest.raises(ValueError, match="two separate visits"):
        fit_model(np.zeros((4, 2)), np.zeros(4), np.array([True, False] * 2), np.zeros(4))


def test_any_flagged_region_is_enough(checker, tmp_path):
    """A second, empty region on the same camera must not mask a hit on the first."""
    cfg = settings(tmp_path)
    cfg["detector"]["regions"]["cameras"]["Living Room"].append(
        {"name": "rug", "view": [0.0, 0.0, 0.5, 0.5], "model": str(tmp_path / "m.npz")})
    two = RegionChecker.from_settings(cfg, embed)
    r = two.check("living-room", [frame(tmp_path / "f.jpg", dog=True)])
    assert r.flagged and r.region == "couch"


def test_review_sheet_gains_a_zoom_row_only_when_enabled(tmp_path):
    f = [frame(tmp_path / f"frame-{i}.jpg") for i in range(2)]
    plain = cv2.imread(str(contact_sheet(f, tmp_path / "a.jpg", "x")))
    zooms = zooms_for(settings(tmp_path), "living-room")
    zoomed = cv2.imread(str(contact_sheet(f, tmp_path / "b.jpg", "x", zooms=zooms)))
    assert zoomed.shape[1] == plain.shape[1] and zoomed.shape[0] > plain.shape[0]


def test_cached_sheet_is_rebuilt_when_a_region_is_enabled(tmp_path):
    frame(tmp_path / "frame-0.jpg")
    e = PendingEvent(tmp_path, {"camera_id": "living-room", "timestamp": "2026-01-01T00:00:00+00:00",
                                "frames": ["frame-0.jpg"]})
    before = cv2.imread(str(event_sheet(e))).shape[0]
    assert cv2.imread(str(event_sheet(e, zooms_for(settings(tmp_path), "living-room")))).shape[0] > before
