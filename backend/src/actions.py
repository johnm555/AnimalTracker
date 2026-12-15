"""Action detection: what the animal was seen (and heard) *doing* in one clip.

The tracker answers "where is it". This module answers a narrower question
about a single clip that the identity layer already accepted as the enrolled
animal: did it ring the bells, wait at a door, drink, eat, pee or poop?

It is plain geometry over evidence, like the state machine: no model runs
here. Detectors upstream turn frames and audio into `ClipEvidence`
(boxes, keypoints, posture, people, sound labels); `ActionDetector` turns that
evidence into `notification.ActionEvent`s using regions the owner marks per
camera in `cameras.yaml`:

    actions:
      kitchen-cam:
        - {kind: water, box: [0.48, 0.73, 0.55, 0.90]}
        - {kind: food,  box: [0.55, 0.73, 0.62, 0.90]}
      doorbell:
        - {kind: door,  box: [0.30, 0.20, 0.70, 1.00]}
        - {kind: bells, box: [0.44, 0.41, 0.47, 0.64]}
      yard-cam:
        - {kind: potty, box: [0.10, 0.50, 0.60, 1.00]}

Boxes are [x0, y0, x1, y1] as fractions of the frame, origin top-left.

**Never guess.** Every rule needs the evidence it names. A posture that is not
clearly standing or lying produces no door action; bowls and potty need body
pose keypoints, not just a box near the bowl; bells need the bell sound *and*
the animal waiting at the door before it, head up at the strap, and a person
at the bell moment means someone opened the door, so no bell action at all.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from .notification import ActionEvent
from .state_machine import normalize_camera_id

Box = tuple[float, float, float, float]
"""(x0, y0, x1, y1), fractions of the frame, origin top-left."""

REGION_KINDS = ("bells", "door", "water", "food", "potty")

BELL_SOUNDS = frozenset({"bell", "chime", "jingle_bell", "wind_chime", "tubular_bells",
                         "bicycle_bell", "cowbell", "church_bell", "door_bell"})
"""SoundAnalysis (version1) labels a strap of brass bells has been heard as."""

STANDING, LYING, SQUATTING, LEG_LIFT, UNKNOWN = "standing", "lying", "squatting", "leg_lift", "unknown"


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Region:
    kind: str
    box: Box
    label: str | None = None
    """Owner's name for the spot, used in texts ("By the back door")."""

    def contains(self, x: float, y: float) -> bool:
        x0, y0, x1, y1 = self.box
        return x0 <= x <= x1 and y0 <= y <= y1

    def overlap_of(self, box: Box) -> float:
        """Fraction of `box` that lies inside this region."""
        x0, y0, x1, y1 = box
        area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
        if area == 0:
            return 0.0
        rx0, ry0, rx1, ry1 = self.box
        ix = max(0.0, min(x1, rx1) - max(x0, rx0))
        iy = max(0.0, min(y1, ry1) - max(y0, ry0))
        return ix * iy / area


def parse_regions(data: dict[str, Any] | None) -> dict[str, list[Region]]:
    """`actions:` block of cameras.yaml → {camera_id: [Region]}. Raises on bad input."""
    out: dict[str, list[Region]] = {}
    for camera, specs in ((data or {}).get("actions") or {}).items():
        regions = []
        for spec in specs or []:
            kind = str(spec.get("kind", ""))
            if kind not in REGION_KINDS:
                raise ValueError(f"actions.{camera}: unknown region kind '{kind}' ({' | '.join(REGION_KINDS)})")
            box = tuple(float(v) for v in spec.get("box") or ())
            if len(box) != 4 or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1):
                raise ValueError(f"actions.{camera}.{kind}: box must be [x0, y0, x1, y1] fractions, x0<x1, y0<y1")
            label = str(spec["label"]).strip() if spec.get("label") else None
            regions.append(Region(kind, box, label))  # type: ignore[arg-type]
        out[normalize_camera_id(camera)] = regions
    return out


@dataclass
class ActionSettings:
    enabled: bool = False
    min_frames: int = 2
    """Frames that must agree before a door, bowl or potty action counts."""
    posture_agreement: float = 0.6
    """Share of the frames *with a readable posture* that must agree."""
    lying_max_ratio: float = 0.35
    """Box height / width (in pixels) at or below this reads as lying. Only a
    fallback when body pose gave no posture: a dog standing side-on measures
    ~0.45 and one lying end-on ~0.9-1.0, so the band in between is no call."""
    standing_min_ratio: float = 1.10
    """Box height / width (in pixels) at or above this reads as standing."""
    door_overlap: float = 0.5
    """Share of the animal's box that must be inside the door region."""
    squat_min_seconds: float = 5.0
    """A squat must last this long to count as pooping: a quick sit matches the
    same joint shape."""
    bell_confidence: float = 0.5
    bell_window_seconds: float = 3.0
    """The animal must be at the bells within this long of the bell sound."""
    bell_lead_seconds: float = 1.0
    """...and already at the door (or bells) this long before the first bell:
    walking up and waiting, not coming in through a door that rang as it opened."""

    @classmethod
    def from_settings(cls, settings: dict[str, Any] | None) -> "ActionSettings":
        d = (settings or {}).get("actions") or {}
        base = cls()
        return cls(**{k: type(getattr(base, k))(d[k]) for k in base.__dataclass_fields__ if k in d})


# --------------------------------------------------------------------------- #
# Evidence
# --------------------------------------------------------------------------- #

@dataclass
class FrameEvidence:
    t: float
    """Seconds from the start of the clip."""
    animal_box: Box | None = None
    keypoints: dict[str, tuple[float, float]] = field(default_factory=dict)
    """Body-pose joints (top-left fractions) by Vision name: nose, left_front_paw, ..."""
    pose_posture: str | None = None
    """Posture read from keypoints upstream, when the pose model gave one."""
    person: bool = False


@dataclass
class SoundHit:
    label: str
    confidence: float
    t: float


@dataclass
class ClipEvidence:
    camera_id: str
    zone: str
    started_at: datetime
    frames: list[FrameEvidence] = field(default_factory=list)
    sounds: list[SoundHit] = field(default_factory=list)
    frame_aspect: float = 16 / 9
    """Frame width / height, to read box shapes in pixels."""

    @property
    def person_seen(self) -> bool:
        return any(f.person for f in self.frames)


def box_posture(box: Box, frame_aspect: float, s: ActionSettings) -> str:
    x0, y0, x1, y1 = box
    w_px, h_px = (x1 - x0) * frame_aspect, (y1 - y0)
    if w_px <= 0:
        return UNKNOWN
    ratio = h_px / w_px
    if ratio <= s.lying_max_ratio:
        return LYING
    if ratio >= s.standing_min_ratio:
        return STANDING
    return UNKNOWN


def _majority(values: list[str], share: float, min_read: int = 2) -> str:
    """The posture most read frames agree on. Frames with no posture don't vote:
    replay showed a clear lying clip with 3 readable frames out of 8 lost to the
    unreadable ones. At least `min_read` frames must have a posture."""
    read = [v for v in values if v != UNKNOWN]
    if len(read) < min_read:
        return UNKNOWN
    value, n = Counter(read).most_common(1)[0]
    return value if n / len(read) >= share else UNKNOWN


def _center(box: Box) -> tuple[float, float]:
    return ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)


def _overlaps(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #

class ActionDetector:
    def __init__(self, regions: dict[str, list[Region]], settings: ActionSettings | None = None) -> None:
        self.regions = regions
        self.settings = settings or ActionSettings()

    def detect(self, clip: ClipEvidence) -> list[ActionEvent]:
        regions = self.regions.get(normalize_camera_id(clip.camera_id), [])
        if not regions:
            return []
        out: list[ActionEvent] = []
        # Bells hang on a door, so one label on either names both.
        door_label = next((r.label for r in regions if r.kind in ("door", "bells") and r.label), None)
        for region in regions:
            rule = {"bells": self._bells, "door": self._door,
                    "water": self._bowl, "food": self._bowl, "potty": self._potty}[region.kind]
            event = rule(clip, region)
            if event is not None:
                place = region.label or (door_label if region.kind in ("door", "bells") else None)
                out.append(replace(event, place=place) if place else event)
        # Ringing the bells at a door says more than waiting at it.
        if any(e.kind == "rang_bells" and len(e.evidence) > 1 for e in out):
            out = [e for e in out if e.kind not in ("standing_at_door", "lying_at_door")]
        return out

    def _event(self, clip: ClipEvidence, kind: str, frames: list[FrameEvidence],
               evidence: tuple[str, ...] = ("image",)) -> ActionEvent:
        t0, t1 = frames[0].t, frames[-1].t
        return ActionEvent(kind=kind, zone=clip.zone, at=clip.started_at + timedelta(seconds=t0),
                           camera_id=normalize_camera_id(clip.camera_id),
                           duration_seconds=(t1 - t0) or None, evidence=evidence)

    def _door(self, clip: ClipEvidence, region: Region) -> ActionEvent | None:
        s = self.settings
        if clip.person_seen:
            return None  # someone is there: being let through, not waiting
        at_door = [f for f in clip.frames
                   if f.animal_box is not None and region.overlap_of(f.animal_box) >= s.door_overlap]
        if len(at_door) < s.min_frames:
            return None
        postures = [f.pose_posture or box_posture(f.animal_box, clip.frame_aspect, s)  # type: ignore[arg-type]
                    for f in at_door]
        posture = _majority(postures, s.posture_agreement, s.min_frames)
        if posture == STANDING:
            return self._event(clip, "standing_at_door", at_door)
        if posture == LYING:
            return self._event(clip, "lying_at_door", at_door)
        return None

    def _bells(self, clip: ClipEvidence, region: Region) -> ActionEvent | None:
        s = self.settings
        heard = [h for h in clip.sounds if h.label in BELL_SOUNDS and h.confidence >= s.bell_confidence]
        if not heard:
            return None
        first = min(h.t for h in heard)

        def near_bell(f: FrameEvidence) -> bool:
            return any(abs(f.t - h.t) <= s.bell_window_seconds for h in heard)

        # A person opening the door rings the strap too, so a person *at the
        # bell moment* vetoes it. A person later in the clip is what usually
        # follows a real ring (someone comes to let him out), so it doesn't.
        if any(f.person and near_bell(f) for f in clip.frames):
            return None

        # At the bells near the sound, with the head up at the strap: the top of
        # the box at or above the strap's middle. Lying in front of an open door
        # overlaps the bottom of the bells box (box top ~0.62 in replay; real
        # rings 0.44-0.53).
        strap_mid = (region.box[1] + region.box[3]) / 2
        near = [f for f in clip.frames
                if f.animal_box is not None and _overlaps(f.animal_box, region.box)
                and f.animal_box[1] <= strap_mid and near_bell(f)]
        # Replay case: a door with the strap on it swung open, the bells rang,
        # and the animal walked in through it a second later, over the bells box.
        # A ring to go out has the animal waiting there *before* the sound.
        waiting = self._waiting_area(clip, region)
        was_waiting = any(f.animal_box is not None and f.t <= first - s.bell_lead_seconds
                          and any(_overlaps(f.animal_box, w) for w in waiting) for f in clip.frames)
        if near and was_waiting:
            return self._event(clip, "rang_bells", near, ("image", "sound"))
        # Heard but not seen ringing: recorded as unconfirmed, never buzzed.
        return self._event(clip, "rang_bells", [FrameEvidence(t=first)], ("sound",))

    def _waiting_area(self, clip: ClipEvidence, bells: Region) -> list[Box]:
        doors = [r.box for r in self.regions.get(normalize_camera_id(clip.camera_id), []) if r.kind == "door"]
        return doors or [bells.box]

    def _bowl(self, clip: ClipEvidence, region: Region) -> ActionEvent | None:
        at = [f for f in clip.frames if "nose" in f.keypoints and region.contains(*f.keypoints["nose"])]
        if len(at) < self.settings.min_frames:
            return None
        return self._event(clip, "drinking" if region.kind == "water" else "eating", at)

    def _potty(self, clip: ClipEvidence, region: Region) -> ActionEvent | None:
        s = self.settings
        inside = [f for f in clip.frames
                  if f.animal_box is not None and region.contains(*_center(f.animal_box)) and f.pose_posture]
        if len(inside) < s.min_frames:
            return None
        posture = _majority([f.pose_posture or UNKNOWN for f in inside], s.posture_agreement, s.min_frames)
        if posture == SQUATTING:
            squats = [f for f in inside if f.pose_posture == SQUATTING]
            if squats[-1].t - squats[0].t < s.squat_min_seconds:
                return None
            return self._event(clip, "pooped", inside)
        if posture == LEG_LIFT:
            return self._event(clip, "peed", inside)
        return None
