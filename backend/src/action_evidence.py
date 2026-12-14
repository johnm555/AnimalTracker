"""Evidence for action rules, from one accepted clip's frames (and later its audio).

`VisionEvidence` runs three Apple Vision requests per frame on the Mac:

    VNRecognizeAnimalsRequest      the animal's box (same request as the gate)
    VNDetectHumanRectanglesRequest is a person in the frame?
    VNDetectAnimalBodyPoseRequest  joints (nose, paws, tail) — macOS 14+

and `pose_posture()` reads standing / squatting / leg lift from the joints.
Everything that is not clearly one of those stays `None`, and the rules in
actions.py then decide nothing.

`ActionRunner` glues it together for the poller: regions for the camera →
evidence → `ActionDetector` → `NotificationService.handle_action`. It never
raises into the poller: a broken action pass must not cost a sighting.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from .actions import (LEG_LIFT, LYING, SQUATTING, STANDING, ActionDetector, ClipEvidence, FrameEvidence,
                      SoundHit)
from .notification import ActionEvent
from .state_machine import normalize_camera_id

log = logging.getLogger(__name__)

Point = tuple[float, float]
"""(x, y), fractions of the frame, origin top-left."""

MIN_JOINT_CONFIDENCE = 0.3


# --------------------------------------------------------------------------- #
# Posture from joints (pure, unit-tested)
# --------------------------------------------------------------------------- #

def _joint(joints: dict[str, Point], *names: str) -> Point | None:
    for n in names:
        if n in joints:
            return joints[n]
    return None


def pose_posture(joints: dict[str, Point], box: tuple[float, float, float, float]) -> str | None:
    """standing | lying | squatting | leg_lift from body-pose joints, or None when unclear.

    Heights are "how far above the ground", in units of the animal's box
    height (y grows downwards). The ground is the paws when Vision found them,
    else the bottom of the box. Thresholds come from replaying 263 clips on
    the deployment Mac (2026-12-14): lying at a door put the neck at
    0.17-0.43; a walking stride lifts one back paw up to 0.48, so a leg lift
    needs 0.40 and the potty rule also needs it in several frames.
    """
    x0, y0, x1, y1 = box
    h = y1 - y0
    if h <= 0:
        return None
    lbp, rbp = _joint(joints, "left_back_paw"), _joint(joints, "right_back_paw")
    front = [p for p in (_joint(joints, "left_front_paw"), _joint(joints, "right_front_paw")) if p]
    hip, neck = _joint(joints, "tail_top"), _joint(joints, "neck")

    if lbp and rbp and abs(lbp[1] - rbp[1]) >= 0.40 * h:
        return LEG_LIFT
    if neck is None:
        return None
    front_ground = max(p[1] for p in front) if front else y1
    back_ground = max(p[1] for p in (lbp, rbp) if p) if (lbp or rbp) else y1
    neck_h = (front_ground - neck[1]) / h
    hip_h = (back_ground - hip[1]) / h if hip is not None else None

    if neck_h < 0.45 and (hip_h is None or hip_h < 0.30):
        return LYING
    if hip_h is None:
        return None
    if hip_h <= 0.25 and neck_h >= 0.45:
        return SQUATTING  # also a sit: actions.py needs it to last before calling it potty
    if hip_h >= 0.45 and neck_h >= 0.45:
        return STANDING
    return None


def normalize_joint_name(name: str) -> str:
    """Vision's joint keys ("animal_joint_left_back_paw", "leftBackPaw", ...) → left_back_paw."""
    import re

    n = str(name)
    n = re.sub(r"(?<!^)(?=[A-Z])", "_", n).lower()
    for prefix in ("animal_joint_", "vn_animal_body_pose_observation_joint_name_"):
        if n.startswith(prefix):
            n = n[len(prefix):]
    # Vision's neck joint is spelled "animal_joint_heck" (VNAnimalBodyPoseObservationJointNameNeck).
    return "neck" if n == "heck" else n


# --------------------------------------------------------------------------- #
# Apple Vision
# --------------------------------------------------------------------------- #

@dataclass
class VisionFrame:
    animal_box: tuple[float, float, float, float] | None
    joints: dict[str, Point]
    person: bool


class VisionEvidence:
    """Per-frame boxes, people and joints from Apple Vision (PyObjC)."""

    def __init__(self) -> None:
        self._vision: Any = None
        self._gate: Any = None

    def available(self) -> bool:
        if self._vision is not None:
            return True
        try:
            import Vision  # type: ignore
        except ImportError:  # pragma: no cover - depends on the host
            return False
        from .dog_detector import AppleVisionBackend

        self._vision = Vision
        self._gate = AppleVisionBackend()
        return self._gate.available()

    @staticmethod
    def _top_left(rect: Any) -> tuple[float, float, float, float]:
        x, y = float(rect.origin.x), float(rect.origin.y)
        w, h = float(rect.size.width), float(rect.size.height)
        return (x, 1.0 - (y + h), x + w, 1.0 - y)

    def frame(self, image: Path | str) -> VisionFrame:  # pragma: no cover - needs macOS
        if not self.available():
            raise RuntimeError("Apple Vision not available")
        Vision = self._vision
        cg = self._gate._cg_image(image)
        animals = Vision.VNRecognizeAnimalsRequest.alloc().init()
        humans = Vision.VNDetectHumanRectanglesRequest.alloc().init()
        requests = [animals, humans]
        pose = None
        if hasattr(Vision, "VNDetectAnimalBodyPoseRequest"):
            pose = Vision.VNDetectAnimalBodyPoseRequest.alloc().init()
            requests.append(pose)
        handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg, None)
        ok, err = handler.performRequests_error_(requests, None)
        if not ok:
            raise RuntimeError(f"Vision request failed: {err}")

        best = max(animals.results() or [], key=lambda o: float(o.confidence()), default=None)
        box = self._top_left(best.boundingBox()) if best is not None else None
        person = any(float(o.confidence()) >= 0.5 for o in (humans.results() or []))

        joints: dict[str, Point] = {}
        if pose is not None and pose.results():
            obs = max(pose.results(), key=lambda o: float(o.confidence()))
            points, _ = obs.recognizedPointsForJointsGroupName_error_(
                Vision.VNAnimalBodyPoseObservationJointsGroupNameAll, None)
            for name, p in (points or {}).items():
                if float(p.confidence()) >= MIN_JOINT_CONFIDENCE:
                    loc = p.location()
                    joints[normalize_joint_name(name)] = (float(loc.x), 1.0 - float(loc.y))
        return VisionFrame(box, joints, person)


def frame_evidence(t: float, vf: VisionFrame) -> FrameEvidence:
    posture = None
    if vf.animal_box is not None and vf.joints:
        posture = pose_posture(vf.joints, vf.animal_box)
    return FrameEvidence(t=t, animal_box=vf.animal_box, keypoints=dict(vf.joints),
                         pose_posture=posture, person=vf.person)


def image_aspect(path: Path | str) -> float:
    from PIL import Image

    with Image.open(path) as im:
        w, h = im.size
    return w / h if h else 16 / 9


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #

FrameReader = Callable[[Path], VisionFrame]
SoundReader = Callable[[Path], list[SoundHit]]


class ActionRunner:
    def __init__(self, detector: ActionDetector, zone_for_camera: Callable[[str], str | None],
                 on_action: Callable[[ActionEvent], Any], read_frame: FrameReader | None = None,
                 read_sound: SoundReader | None = None) -> None:
        self.detector = detector
        self.zone_for_camera = zone_for_camera
        self.on_action = on_action
        self._vision = VisionEvidence() if read_frame is None else None
        self.read_frame = read_frame or (lambda p: self._vision.frame(p))  # type: ignore[union-attr]
        self.read_sound = read_sound
        self.runs = 0
        self.actions = 0
        self.errors = 0

    def wants(self, camera_id: str) -> bool:
        return self.detector.settings.enabled and bool(
            self.detector.regions.get(normalize_camera_id(camera_id)))

    def run(self, camera_id: str, started_at: datetime, frame_paths: Sequence[Path],
            offsets: Sequence[float] | None = None, clip: Path | None = None) -> list[ActionEvent]:
        """Detect and deliver actions for one accepted clip. Never raises."""
        if not self.wants(camera_id) or not frame_paths:
            return []
        zone = self.zone_for_camera(normalize_camera_id(camera_id))
        if zone is None:
            return []
        self.runs += 1
        try:
            offsets = list(offsets) if offsets else [float(i) for i in range(len(frame_paths))]
            frames = [frame_evidence(t, self.read_frame(Path(p))) for t, p in zip(offsets, frame_paths)]
            sounds: list[SoundHit] = []
            if self.read_sound is not None and clip is not None and Path(clip).suffix.lower() == ".mp4":
                try:
                    sounds = self.read_sound(Path(clip))
                except Exception as e:  # sound is optional evidence
                    log.warning("sound evidence failed for %s: %s", clip, e)
            evidence = ClipEvidence(camera_id=camera_id, zone=zone, started_at=started_at,
                                    frames=frames, sounds=sounds,
                                    frame_aspect=image_aspect(frame_paths[0]))
            events = self.detector.detect(evidence)
        except Exception as e:
            self.errors += 1
            log.warning("action detection failed on %s: %s: %s", camera_id, type(e).__name__, e)
            return []
        for ev in events:
            self.actions += 1
            log.info("  ++ action %s at %s (%s)", ev.kind, ev.zone, "+".join(ev.evidence))
            try:
                self.on_action(ev)
            except Exception as e:
                log.error("action notification failed: %s", e)
        return events

    def stats(self) -> dict[str, Any]:
        return {"runs": self.runs, "actions": self.actions, "errors": self.errors}
