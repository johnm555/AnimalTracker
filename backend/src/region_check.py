"""Second look at a named part of one camera's view (P4-34, ADR-020).

Some cameras see a resting spot that is small in the frame, e.g. a couch
through a doorway, about 190 px wide in a 1024 px frame. A dark dog lying there
does not move either local model: Apple Vision never localised him on it, and
the full-frame embedding scores the room (dog on couch ~0.31, empty couch
~0.30). Those events were discarded unreviewed.

This module looks at the configured region alone and combines two signals:

    probe   ridge classifier on the DINOv2 embedding of the region's focus box
    dark    share of the seat polygon much darker than the region's own light

Each is ranked against held-out empty-region scores and the ranks are added, so
neither signal's scale matters.

**It can only turn a discard into a review.** `LocalPipeline` consults it after
deciding NO_ANIMAL and nowhere else. A dark blanket can trip it, so a hit is
never a sighting, never an observation and never a location. Off by default
(`detector.regions.enabled`).

Only the event's middle frame is scored, because that is what was measured;
taking the best of all frames would raise the false-alarm rate by an unknown
amount. Models are fitted by `scripts/region_model.py`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

from . import paths
from .state_machine import normalize_camera_id

log = logging.getLogger(__name__)

DARK_RATIO = 0.3
"""A seat pixel counts as dark below this fraction of the region's bright level."""

FULL_BOX = (0.0, 0.0, 1.0, 1.0)


def _box(value: Any, what: str) -> tuple[float, float, float, float]:
    b = tuple(float(v) for v in value)
    if len(b) != 4 or not (0 <= b[0] < b[2] <= 1 and 0 <= b[1] < b[3] <= 1):
        raise ValueError(f"{what} must be [x0, y0, x1, y1] fractions with x0<x1 and y0<y1, got {value!r}")
    return b  # type: ignore[return-value]


@dataclass(frozen=True)
class Region:
    camera_id: str
    name: str
    view: tuple[float, float, float, float]
    """Crop of the frame, as fractions from the top-left. Shown on review sheets."""
    focus: tuple[float, float, float, float] = FULL_BOX
    """Part of `view` that is embedded."""
    seat: tuple[tuple[float, float], ...] = ((0, 0), (1, 0), (1, 1), (0, 1))
    """Polygon inside `view` where an animal would lie; the dark signal's area."""
    model: Path | None = None

    @classmethod
    def from_dict(cls, camera_id: str, d: dict[str, Any]) -> "Region":
        cam, name = normalize_camera_id(camera_id), str(d["name"])
        seat = tuple((float(x), float(y)) for x, y in d.get("seat") or cls.seat)
        if len(seat) < 3:
            raise ValueError(f"region {cam}/{name}: seat needs at least 3 points")
        return cls(cam, name, _box(d["view"], "view"), _box(d.get("focus") or FULL_BOX, "focus"), seat,
                   paths.resolve(d.get("model") or f"region_models/{cam}-{name}/model.npz"))

    def crop(self, frame: Any) -> Any:
        return _cut(frame, self.view)


def _cut(image: Any, box: Sequence[float]) -> Any:
    h, w = image.shape[:2]
    return image[int(box[1] * h):int(box[3] * h), int(box[0] * w):int(box[2] * w)]


def regions_from_settings(settings: dict[str, Any] | None, *, require_enabled: bool = True) -> list[Region]:
    d = ((settings or {}).get("detector") or {}).get("regions") or {}
    if require_enabled and not d.get("enabled", False):
        return []
    return [Region.from_dict(cam, r) for cam, rs in (d.get("cameras") or {}).items() for r in rs or []]


def zooms_for(settings: dict[str, Any] | None, camera_id: str) -> list[Region]:
    """Regions to enlarge on this camera's review sheets (none while disabled)."""
    cam = normalize_camera_id(camera_id)
    return [r for r in regions_from_settings(settings) if r.camera_id == cam]


# -- signals ------------------------------------------------------------- #

def dark_fraction(region: Region, view: Any) -> float:
    import cv2

    h, w = view.shape[:2]
    mask = np.zeros((h, w), np.uint8)
    cv2.fillPoly(mask, [np.array([(int(x * w), int(y * h)) for x, y in region.seat], np.int32)], 1)
    grey = view.astype(float).mean(axis=2)
    seat = grey[mask > 0]
    # Relative to this frame's own light, so day, lamp and IR are comparable.
    return float((seat < DARK_RATIO * np.percentile(grey, 85)).mean()) if seat.size else 0.0


def _rank(table: np.ndarray, value: float) -> float:
    """Share of empty-region scores below `value`."""
    return float(np.searchsorted(table, value)) / max(1, len(table))


@dataclass
class RegionModel:
    mean: np.ndarray
    weights: np.ndarray
    empty_probe: np.ndarray
    empty_dark: np.ndarray
    threshold: float

    def score(self, vector: np.ndarray, dark: float) -> float:
        return (_rank(self.empty_probe, float((vector - self.mean) @ self.weights))
                + _rank(self.empty_dark, dark))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(path, mean=self.mean, weights=self.weights, empty_probe=self.empty_probe,
                 empty_dark=self.empty_dark, threshold=np.array(self.threshold))

    @classmethod
    def load(cls, path: Path) -> "RegionModel":
        with np.load(path, allow_pickle=False) as z:
            return cls(z["mean"], z["weights"], z["empty_probe"], z["empty_dark"], float(z["threshold"]))


def fit_probe(x: np.ndarray, y: np.ndarray, ridge: float = 1e-2) -> tuple[np.ndarray, np.ndarray]:
    """Class-balanced ridge classifier; returns (mean, weights)."""
    mean = x.mean(0)
    c = x - mean
    w = np.where(y, 0.5 / max(1, y.sum()), 0.5 / max(1, (~y).sum()))
    a = (c * w[:, None]).T @ c + ridge * np.eye(c.shape[1])
    return mean, np.linalg.solve(a, (w * np.where(y, 1.0, -1.0)) @ c)


def fit_model(x: np.ndarray, dark: np.ndarray, y: np.ndarray, groups: np.ndarray,
              false_alarm_rate: float = 0.10) -> tuple[RegionModel, np.ndarray]:
    """Fit on everything; calibrate and report on held-out groups only.

    A dog asleep for two hours yields dozens of near-identical frames, so a
    random split would be testing on the training set. `groups` ties each event
    to one visit and whole visits are held out together. Returns the model and
    the held-out hit for every row.
    """
    ids = np.unique(groups)
    if len(ids) < 2 or not y.any() or y.all():
        raise ValueError("need occupied and empty examples from at least two separate visits")
    probe = np.zeros(len(y))
    for g in ids:
        te = groups == g
        mean, w = fit_probe(x[~te], y[~te])
        probe[te] = (x[te] - mean) @ w

    def combined(tables: np.ndarray, rows: np.ndarray) -> np.ndarray:
        p, d = np.sort(probe[tables]), np.sort(dark[tables])
        return np.array([_rank(p, probe[i]) + _rank(d, dark[i]) for i in np.flatnonzero(rows)])

    hits = np.zeros(len(y), bool)
    for g in ids:
        te, empty = groups == g, (groups != g) & ~y
        cut = np.quantile(combined(empty, empty), 1 - false_alarm_rate)
        hits[te] = combined(empty, te) > cut
    mean, w = fit_probe(x, y)
    model = RegionModel(mean, w, np.sort(probe[~y]), np.sort(dark[~y]),
                        float(np.quantile(combined(~y, ~y), 1 - false_alarm_rate)))
    return model, hits


# -- runtime ------------------------------------------------------------- #

@dataclass
class RegionResult:
    region: str
    flagged: bool
    score: float = 0.0
    threshold: float = 0.0
    error: str | None = None

    def reason(self) -> str:
        if self.error:
            return f"{self.region} check failed ({self.error})"
        return f"{self.region} region score {self.score:.2f} vs {self.threshold:.2f}"

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"region": self.region, "flagged": self.flagged,
                             "score": round(self.score, 4), "threshold": round(self.threshold, 4)}
        if self.error:
            d["error"] = self.error
        return d


@dataclass
class RegionChecker:
    regions: list[Region]
    embed: Callable[[Any], Any]
    """BGR image -> embedding (LocalDetector.embed)."""
    counts: dict[str, int] = field(default_factory=lambda: {"checked": 0, "flagged": 0, "errors": 0})
    _models: dict[Path, RegionModel] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings: dict[str, Any] | None,
                      embed: Callable[[Any], Any]) -> "RegionChecker | None":
        regions = regions_from_settings(settings)
        return cls(regions, embed) if regions else None

    def features(self, region: Region, view: Any) -> tuple[np.ndarray, float]:
        return (np.asarray(self.embed(_cut(view, region.focus)), dtype=float),
                dark_fraction(region, view))

    def check(self, camera_id: str | None, frame_paths: Sequence[Path | str]) -> RegionResult | None:
        """Strongest result for this camera, or None if it has no regions.

        An error counts as flagged: the caller is about to discard the event,
        and a broken check is no reason to throw a sighting away.
        """
        cam = normalize_camera_id(camera_id) if camera_id else None
        mine = [r for r in self.regions if r.camera_id == cam]
        if not mine or not frame_paths:
            return None
        results = [self._check_one(r, frame_paths) for r in mine]
        best = max(results, key=lambda r: (r.flagged, r.score - r.threshold))
        self.counts["checked"] += 1
        self.counts["flagged"] += best.flagged
        self.counts["errors"] += any(r.error is not None for r in results)
        return best

    def _check_one(self, region: Region, frame_paths: Sequence[Path | str]) -> RegionResult:
        import cv2

        try:
            assert region.model is not None
            if region.model not in self._models:
                self._models[region.model] = RegionModel.load(region.model)
            model = self._models[region.model]
            path = list(frame_paths)[len(frame_paths) // 2]
            frame = cv2.imread(str(path))
            if frame is None:
                raise ValueError(f"could not read {path}")
            score = model.score(*self.features(region, region.crop(frame)))
            return RegionResult(region.name, score > model.threshold, score, model.threshold)
        except Exception as e:
            log.warning("region check %s/%s failed: %s: %s", region.camera_id, region.name, type(e).__name__, e)
            return RegionResult(region.name, True, error=f"{type(e).__name__}: {e}"[:200])
