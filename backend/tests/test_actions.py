"""Action rules: geometry over evidence, and no action without the evidence it names."""

from datetime import datetime, timezone

import pytest

from src.actions import (LEG_LIFT, LYING, SQUATTING, STANDING, UNKNOWN, ActionDetector, ActionSettings,
                         ClipEvidence, FrameEvidence, Region, SoundHit, box_posture, parse_regions)

T0 = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)

REGIONS = parse_regions({"actions": {
    "Doorbell": [{"kind": "door", "box": [0.3, 0.2, 0.7, 1.0]},
                 {"kind": "bells", "box": [0.44, 0.41, 0.47, 0.64]}],
    "kitchen-cam": [{"kind": "water", "box": [0.48, 0.73, 0.55, 0.90]},
                    {"kind": "food", "box": [0.55, 0.73, 0.62, 0.90]}],
    "yard-cam": [{"kind": "potty", "box": [0.1, 0.5, 0.6, 1.0]}],
}})

# Boxes on a 16:9 frame. Standing: tall-ish; lying: long and low.
STAND = (0.42, 0.30, 0.58, 0.95)   # h/w in px = 0.65 / (0.16*16/9) ≈ 2.3
LIE = (0.32, 0.75, 0.68, 0.95)     # 0.20 / (0.36*16/9) ≈ 0.31


def clip(camera, frames, sounds=(), zone="front-door"):
    return ClipEvidence(camera_id=camera, zone=zone, started_at=T0, frames=list(frames), sounds=list(sounds))


def detect(c, **kw):
    return ActionDetector(REGIONS, ActionSettings(enabled=True, **kw)).detect(c)


def kinds(events):
    return [(e.kind, e.evidence) for e in events]


def test_parse_regions_normalises_cameras_and_validates():
    assert "doorbell" in REGIONS and REGIONS["doorbell"][0] == Region("door", (0.3, 0.2, 0.7, 1.0))
    with pytest.raises(ValueError):
        parse_regions({"actions": {"cam": [{"kind": "sofa", "box": [0, 0, 1, 1]}]}})
    with pytest.raises(ValueError):
        parse_regions({"actions": {"cam": [{"kind": "door", "box": [0.5, 0, 0.4, 1]}]}})


def test_box_posture_reads_pixel_shape():
    s = ActionSettings()
    assert box_posture(STAND, 16 / 9, s) == STANDING
    assert box_posture(LIE, 16 / 9, s) == LYING
    assert box_posture((0.3, 0.5, 0.6, 0.9), 16 / 9, s) == UNKNOWN  # ≈0.75: in between, no call
    # Measured: standing side-on ≈0.45 and lying end-on ≈0.9-1.0 are both no call.
    assert box_posture((0.3, 0.6, 0.7, 0.92), 16 / 9, s) == UNKNOWN
    assert box_posture((0.4, 0.5, 0.6, 0.85), 16 / 9, s) == UNKNOWN


def test_standing_at_the_door():
    events = detect(clip("doorbell", [FrameEvidence(t, STAND) for t in (0, 2, 4)]))
    assert kinds(events) == [("standing_at_door", ("image",))]
    assert events[0].duration_seconds == 4 and events[0].zone == "front-door"
    assert events[0].camera_id == "doorbell"


def test_lying_by_the_door():
    assert kinds(detect(clip("doorbell", [FrameEvidence(t, LIE) for t in (0, 2, 4)]))) == [
        ("lying_at_door", ("image",))]


def test_unreadable_frames_do_not_vote_against_a_clear_posture():
    unclear = (0.3, 0.5, 0.6, 0.9)
    frames = [FrameEvidence(0, LIE), FrameEvidence(1, unclear), FrameEvidence(2, LIE),
              FrameEvidence(3, unclear), FrameEvidence(4, unclear), FrameEvidence(5, LIE)]
    assert kinds(detect(clip("doorbell", frames))) == [("lying_at_door", ("image",))]
    # ...but one readable frame is not enough.
    assert detect(clip("doorbell", [FrameEvidence(0, LIE), FrameEvidence(2, unclear)])) == []


def test_no_door_action_when_posture_is_unclear_or_too_brief():
    mixed = [FrameEvidence(0, STAND), FrameEvidence(2, LIE), FrameEvidence(4, (0.3, 0.5, 0.6, 0.9))]
    assert detect(clip("doorbell", mixed)) == []
    assert detect(clip("doorbell", [FrameEvidence(0, STAND)])) == []


def test_a_person_at_the_bell_moment_means_no_door_or_bell_action():
    frames = [FrameEvidence(t, STAND, person=(t == 2)) for t in (0, 2, 4)]
    assert detect(clip("doorbell", frames, [SoundHit("chime", 0.9, 2)])) == []


def test_a_person_arriving_after_the_ring_does_not_cancel_it():
    """Replay case: he waits at the closed door, rings at 27 s, someone comes ~16 s later."""
    frames = [FrameEvidence(t, STAND) for t in (13, 20, 27)] + [FrameEvidence(43, None, person=True)]
    assert ("rang_bells", ("image", "sound")) in kinds(detect(clip("doorbell", frames, [SoundHit("cowbell", 0.79, 27)])))


def test_lying_in_front_of_an_open_door_is_not_a_ring():
    """Replay case: lying at an open door that swings and rings; his box overlaps the bottom of the strap."""
    lying_low = (0.36, 0.62, 0.66, 0.93)
    frames = [FrameEvidence(t, lying_low) for t in (0, 2, 4)]
    events = detect(clip("doorbell", frames, [SoundHit("chime", 0.8, 3)]))
    assert ("rang_bells", ("image", "sound")) not in kinds(events)


def test_bells_heard_and_seen_are_confirmed_and_replace_the_door_action():
    frames = [FrameEvidence(t, STAND) for t in (0, 2, 4)]
    events = detect(clip("doorbell", frames, [SoundHit("chime", 0.93, 2.5)]))
    assert kinds(events) == [("rang_bells", ("image", "sound"))]


def test_coming_in_through_a_ringing_door_is_not_a_ring():
    """Replay case: the door with the strap swings open (bells at 3 s) and he walks in at 4.8 s."""
    away = (0.8, 0.5, 0.95, 0.9)
    frames = [FrameEvidence(0, None), FrameEvidence(2, away), FrameEvidence(4.8, (0.44, 0.52, 0.53, 0.68)),
              FrameEvidence(6, STAND)]
    events = detect(clip("doorbell", frames, [SoundHit("chime", 0.9, 3.0)]))
    assert ("rang_bells", ("image", "sound")) not in kinds(events)
    assert ("rang_bells", ("sound",)) in kinds(events)


def test_bells_heard_but_not_seen_are_unconfirmed():
    far = (0.0, 0.0, 0.1, 0.2)
    events = detect(clip("doorbell", [FrameEvidence(t, far) for t in (0, 2)], [SoundHit("bell", 0.8, 1)]))
    assert kinds(events) == [("rang_bells", ("sound",))]


def test_quiet_or_unrelated_sounds_ring_nothing():
    frames = [FrameEvidence(t, STAND) for t in (0, 2, 4)]
    assert kinds(detect(clip("doorbell", frames, [SoundHit("chime", 0.3, 2)]))) == [
        ("standing_at_door", ("image",))]
    assert kinds(detect(clip("doorbell", frames, [SoundHit("dog_bark", 0.9, 2)]))) == [
        ("standing_at_door", ("image",))]


def test_bowls_need_the_nose_in_the_bowl_not_just_a_box_nearby():
    box = (0.45, 0.6, 0.65, 0.95)
    nose_in_water = {"nose": (0.50, 0.80)}
    drinking = [FrameEvidence(t, box, nose_in_water) for t in (0, 30, 95)]
    events = detect(clip("kitchen-cam", drinking, zone="kitchen"))
    assert kinds(events) == [("drinking", ("image",))] and events[0].duration_seconds == 95
    eating = [FrameEvidence(t, box, {"nose": (0.58, 0.85)}) for t in (0, 10)]
    assert kinds(detect(clip("kitchen-cam", eating, zone="kitchen"))) == [("eating", ("image",))]
    assert detect(clip("kitchen-cam", [FrameEvidence(t, box) for t in (0, 10)], zone="kitchen")) == []


def test_potty_reads_pose_posture_only():
    box = (0.2, 0.6, 0.4, 0.9)
    squat = [FrameEvidence(t, box, pose_posture=SQUATTING) for t in (0, 3, 6)]
    assert kinds(detect(clip("yard-cam", squat, zone="yard"))) == [("pooped", ("image",))]
    lift = [FrameEvidence(t, box, pose_posture=LEG_LIFT) for t in (0, 3)]
    assert kinds(detect(clip("yard-cam", lift, zone="yard"))) == [("peed", ("image",))]
    # A short squat is a sit.
    sit = [FrameEvidence(t, box, pose_posture=SQUATTING) for t in (0, 2)]
    assert detect(clip("yard-cam", sit, zone="yard")) == []
    # A box alone, with no pose, is never read as potty.
    assert detect(clip("yard-cam", [FrameEvidence(t, box) for t in (0, 3)], zone="yard")) == []


def test_cameras_without_regions_detect_nothing():
    assert detect(clip("garden-cam", [FrameEvidence(t, STAND) for t in (0, 2)])) == []


def test_settings_from_yaml():
    s = ActionSettings.from_settings({"actions": {"enabled": True, "min_frames": 3, "bell_confidence": 0.7}})
    assert s.enabled and s.min_frames == 3 and s.bell_confidence == 0.7


def test_a_door_label_names_the_place_for_door_and_bells():
    regions = parse_regions({"actions": {"doorbell": [
        {"kind": "door", "box": [0.3, 0.2, 0.7, 1.0], "label": "back door"},
        {"kind": "bells", "box": [0.44, 0.41, 0.47, 0.64]}]}})
    frames = [FrameEvidence(t, STAND) for t in (0, 2, 4)]
    rang = ActionDetector(regions, ActionSettings(enabled=True)).detect(
        clip("doorbell", frames, [SoundHit("chime", 0.93, 2.5)]))
    assert [(e.kind, e.place) for e in rang] == [("rang_bells", "back door")]
    waiting = ActionDetector(regions, ActionSettings(enabled=True)).detect(clip("doorbell", frames))
    assert [(e.kind, e.place) for e in waiting] == [("standing_at_door", "back door")]
    assert all(e.place is None for e in detect(clip("doorbell", frames)))
