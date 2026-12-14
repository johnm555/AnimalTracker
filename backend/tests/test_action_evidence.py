"""Pose posture from joints, and the runner that feeds action rules from frames."""

from datetime import datetime, timezone

from PIL import Image

from src.action_evidence import ActionRunner, VisionFrame, normalize_joint_name, pose_posture
from src.actions import LEG_LIFT, SQUATTING, STANDING, ActionDetector, ActionSettings, SoundHit, parse_regions

T0 = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
BOX_H = 0.5


def joints(**pts):
    return {k: v for k, v in pts.items()}


def test_joint_names_from_vision_are_normalised():
    assert normalize_joint_name("animal_joint_left_back_paw") == "left_back_paw"
    assert normalize_joint_name("leftBackPaw") == "left_back_paw"
    assert normalize_joint_name("nose") == "nose"


def test_standing_dog():
    j = joints(neck=(0.3, 0.5), tail_top=(0.6, 0.5), left_front_paw=(0.3, 0.9), right_front_paw=(0.32, 0.9),
               left_back_paw=(0.6, 0.9), right_back_paw=(0.62, 0.9))
    assert pose_posture(j, BOX_H) == STANDING


def test_squatting_dog_has_hips_down_and_front_up():
    j = joints(neck=(0.3, 0.5), tail_top=(0.55, 0.82), left_front_paw=(0.3, 0.9),
               left_back_paw=(0.52, 0.9), right_back_paw=(0.54, 0.9))
    assert pose_posture(j, BOX_H) == SQUATTING


def test_leg_lift_has_one_back_paw_high():
    j = joints(neck=(0.3, 0.5), tail_top=(0.6, 0.5), left_front_paw=(0.3, 0.9),
               left_back_paw=(0.6, 0.9), right_back_paw=(0.66, 0.7))
    assert pose_posture(j, BOX_H) == LEG_LIFT


def test_too_few_joints_is_no_call():
    assert pose_posture(joints(nose=(0.3, 0.5)), BOX_H) is None
    assert pose_posture(joints(tail_top=(0.6, 0.5), left_back_paw=(0.6, 0.9)), BOX_H) is None
    assert pose_posture({}, 0) is None


def frames(tmp_path, n):
    out = []
    for i in range(n):
        p = tmp_path / f"frame-{i:02d}.jpg"
        Image.new("RGB", (160, 90)).save(p)
        out.append(p)
    return out


def runner(read_frame, sent, enabled=True, read_sound=None):
    regions = parse_regions({"actions": {"doorbell": [{"kind": "door", "box": [0.3, 0.2, 0.7, 1.0]},
                                                      {"kind": "bells", "box": [0.44, 0.41, 0.47, 0.64]}]}})
    zones = {"doorbell": "front-door"}
    return ActionRunner(ActionDetector(regions, ActionSettings(enabled=enabled)), zones.get, sent.append,
                        read_frame=read_frame, read_sound=read_sound)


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
