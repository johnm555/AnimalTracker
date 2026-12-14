"""Pose posture from joints, and the runner that feeds action rules from frames."""

from datetime import datetime, timezone

from PIL import Image

from src.action_evidence import ActionRunner, VisionFrame, normalize_joint_name, pose_posture
from src.actions import LEG_LIFT, LYING, SQUATTING, STANDING, ActionDetector, ActionSettings, SoundHit, parse_regions

T0 = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
BOX = (0.25, 0.45, 0.7, 0.95)  # top-left fractions; height 0.5


def joints(**pts):
    return dict(pts)


def test_joint_names_from_vision_are_normalised():
    assert normalize_joint_name("animal_joint_left_back_paw") == "left_back_paw"
    assert normalize_joint_name("leftBackPaw") == "left_back_paw"
    assert normalize_joint_name("nose") == "nose"
    # Apple spells the neck joint "heck"; without this no posture is ever read.
    assert normalize_joint_name("animal_joint_heck") == "neck"


def test_standing_dog():
    j = joints(neck=(0.3, 0.5), tail_top=(0.6, 0.5), left_front_paw=(0.3, 0.9), right_front_paw=(0.32, 0.9),
               left_back_paw=(0.6, 0.9), right_back_paw=(0.62, 0.9))
    assert pose_posture(j, BOX) == STANDING


def test_lying_dog_has_a_low_neck_even_with_paws_hidden():
    # Measured lying at a door: neck 0.17-0.43 of box height above the ground.
    assert pose_posture(joints(neck=(0.3, 0.8), tail_top=(0.6, 0.88)), BOX) == LYING
    assert pose_posture(joints(neck=(0.3, 0.8)), BOX) == LYING


def test_squatting_dog_has_hips_down_and_front_up():
    j = joints(neck=(0.3, 0.5), tail_top=(0.55, 0.82), left_front_paw=(0.3, 0.9),
               left_back_paw=(0.52, 0.9), right_back_paw=(0.54, 0.9))
    assert pose_posture(j, BOX) == SQUATTING


def test_leg_lift_needs_one_back_paw_well_up():
    base = dict(neck=(0.3, 0.5), tail_top=(0.6, 0.5), left_front_paw=(0.3, 0.9), left_back_paw=(0.6, 0.9))
    assert pose_posture(joints(**base, right_back_paw=(0.66, 0.65)), BOX) == LEG_LIFT
    # A walking stride lifts a back paw too (here 0.30 of box height): not a leg lift.
    assert pose_posture(joints(**base, right_back_paw=(0.66, 0.75)), BOX) == STANDING


def test_too_few_joints_is_no_call():
    assert pose_posture(joints(nose=(0.3, 0.5)), BOX) is None
    assert pose_posture(joints(tail_top=(0.6, 0.5), left_back_paw=(0.6, 0.9)), BOX) is None
    assert pose_posture(joints(neck=(0.3, 0.5)), BOX) is None  # neck up, no hips: unclear
    assert pose_posture({}, (0, 0.5, 1, 0.5)) is None


def frames(tmp_path, n):
    out = []
    for i in range(n):
        p = tmp_path / f"frame-{i:02d}.jpg"
        Image.new("RGB", (160, 90)).save(p)
        out.append(p)
    return out


def runner(read_frame, sent, enabled=True, read_sound=None, grab=None):
    regions = parse_regions({"actions": {"doorbell": [{"kind": "door", "box": [0.3, 0.2, 0.7, 1.0]},
                                                      {"kind": "bells", "box": [0.44, 0.41, 0.47, 0.64]}]}})
    zones = {"doorbell": "front-door"}
    return ActionRunner(ActionDetector(regions, ActionSettings(enabled=enabled)), zones.get, sent.append,
                        read_frame=read_frame, read_sound=read_sound, grab=grab)


STAND_BOX = (0.42, 0.30, 0.58, 0.95)


def test_runner_reads_frames_and_delivers_actions(tmp_path):
    sent = []
    r = runner(lambda p: VisionFrame(STAND_BOX, {}, False), sent)
    events = r.run("Doorbell", T0, frames(tmp_path, 3), offsets=[0.0, 2.0, 4.0])
    assert [e.kind for e in events] == ["standing_at_door"] and sent == events
    assert r.stats() == {"runs": 1, "actions": 1, "errors": 0}


def test_runner_adds_sound_from_the_clip(tmp_path):
    sent = []
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"")
    r = runner(lambda p: VisionFrame(STAND_BOX, {}, False), sent,
               read_sound=lambda c: [SoundHit("chime", 0.9, 2.0)])
    events = r.run("doorbell", T0, frames(tmp_path, 3), offsets=[0.0, 2.0, 4.0], clip=clip)
    assert [(e.kind, e.evidence) for e in events] == [("rang_bells", ("image", "sound"))]


def test_runner_skips_cameras_without_regions_and_when_disabled(tmp_path):
    called = []
    r = runner(lambda p: called.append(p), [])
    assert r.run("garden-cam", T0, frames(tmp_path, 2)) == [] and not called
    r = runner(lambda p: called.append(p), [], enabled=False)
    assert r.run("doorbell", T0, frames(tmp_path, 2)) == [] and not called


def test_runner_never_raises(tmp_path):
    def boom(p):
        raise RuntimeError("vision down")
    r = runner(boom, [])
    assert r.run("doorbell", T0, frames(tmp_path, 2)) == []
    assert r.stats()["errors"] == 1


def test_a_failing_sender_does_not_stop_detection(tmp_path):
    def bad_send(ev):
        raise RuntimeError("iMessage down")
    regions = parse_regions({"actions": {"doorbell": [{"kind": "door", "box": [0.3, 0.2, 0.7, 1.0]}]}})
    r = ActionRunner(ActionDetector(regions, ActionSettings(enabled=True)), {"doorbell": "front-door"}.get,
                     bad_send, read_frame=lambda p: VisionFrame(STAND_BOX, {}, False))
    assert len(r.run("doorbell", T0, frames(tmp_path, 3), offsets=[0, 2, 4])) == 1


def test_build_action_runner_is_off_by_default(tmp_path, monkeypatch):
    from src.pipeline import build_action_runner

    class Ctx:
        notifier = object()
        topology = None
    assert build_action_runner({}, Ctx()) is None
    cams = tmp_path / "cameras.yaml"
    cams.write_text("zones: {}\nactions:\n  doorbell:\n    - {kind: door, box: [0.3, 0.2, 0.7, 1.0]}\n")
    monkeypatch.setenv("ANIMAL_TRACKER_CAMERAS", str(cams))

    class Topo:
        @staticmethod
        def zone_for_camera(c):
            return "front-door"

    class Notifier:
        @staticmethod
        def handle_action(ev):
            return None

    class Live:
        notifier = Notifier()
        topology = Topo()
    r = build_action_runner({"actions": {"enabled": True}}, Live())
    assert r is not None and r.wants("doorbell") and not r.wants("garden-cam")


def test_bell_moments_bracket_each_confident_bell():
    from src.action_evidence import bell_moments
    hits = [SoundHit("chime", 0.9, 6.0), SoundHit("chime", 0.3, 20.0), SoundHit("dog_bark", 0.9, 9.0),
            SoundHit("bell", 0.7, 0.5)]
    assert bell_moments(hits, 0.5) == [0.0, 0.5, 1.5, 5.0, 6.0, 7.0]


def test_frames_at_the_bell_moment_confirm_a_ring_the_even_frames_missed(tmp_path):
    """Bell at 6.0 s; the evenly spaced frames (0 / 5 / 9.9 s) show him waiting but never at the bells."""
    sent = []
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"")
    at_bells = (0.40, 0.35, 0.50, 0.70)
    away = (0.0, 0.0, 0.1, 0.2)
    grabbed = []

    def grab(c, times, out_dir):
        grabbed.extend(times)
        paths = []
        for i, t in enumerate(times):
            p = out_dir / f"b{i}.jpg"
            Image.new("RGB", (160, 90)).save(p)
            paths.append((t, p))
        return paths

    def read(p):
        # Waiting at the door at 5.0 s (before the bell), at the bells only in the grabbed frames.
        if p.name.startswith("b"):
            return VisionFrame(at_bells, {}, False)
        return VisionFrame(STAND_BOX if p.name == "frame-01.jpg" else away, {}, False)

    r = runner(read, sent, read_sound=lambda c: [SoundHit("chime", 0.93, 6.0)], grab=grab)
    events = r.run("doorbell", T0, frames(tmp_path, 3), offsets=[0.0, 5.0, 9.9], clip=clip)
    assert grabbed == [5.0, 6.0, 7.0]
    assert [(e.kind, e.evidence) for e in events] == [("rang_bells", ("image", "sound"))]
