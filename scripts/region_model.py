#!/usr/bin/env python
"""Label, fit and check a region model (src/region_check.py, P4-34).

    run.sh region-model sheets <camera> <region> --out DIR
        Numbered contact sheets of the region from archived events, with no
        scores on them, plus index.json mapping number -> event key.
    run.sh region-model import <camera> <region> labels.json
        labels.json: {"<event key>": {"occupied": true, "visit": 3}, "<key>": {"occupied": false}}
        Copies the labelled crops out of staging/archive, which retention
        empties after a few days. Leave out anything you could not decide.
    run.sh region-model fit <camera> <region> [--false-alarms 0.10]
        Fits on the stored crops; prints held-out-by-visit numbers.
    run.sh region-model score <camera> <region> [--since ISO]
        What the model would say about archived events. Read-only.

Works whether or not detector.regions.enabled is on. Never touches the
database, the tracker or pending events.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from src.local_detector import LocalDetector, LocalSettings  # noqa: E402
from src.observation import parse_timestamp  # noqa: E402
from src.region_check import Region, RegionChecker, fit_model, regions_from_settings  # noqa: E402
from src.state_machine import normalize_camera_id  # noqa: E402


def archived(root: Path, camera: str) -> list[Path]:
    return sorted((p for p in root.glob(f"archive/*/{camera}__*") if p.is_dir()), key=lambda p: p.name)


def middle_frame(event: Path) -> Path | None:
    frames = sorted(event.glob("frame-*.jpg"))
    return frames[len(frames) // 2] if frames else None


def nearest_visits(occupied: list[bool], visits: list[int | None]) -> list[int]:
    """Give every empty event the visit of the closest occupied one, in time order."""
    anchors = [(i, v) for i, (o, v) in enumerate(zip(occupied, visits)) if o]
    if not anchors or any(v is None for _, v in anchors):
        raise ValueError("every occupied label needs a visit number")
    return [v if o else min(anchors, key=lambda a: abs(a[0] - i))[1]  # type: ignore[misc]
            for i, (o, v) in enumerate(zip(occupied, visits))]


def dataset_dir(region: Region) -> Path:
    assert region.model is not None
    return region.model.parent / "dataset"


def cmd_sheets(region: Region, root: Path, args: argparse.Namespace) -> None:
    args.out.mkdir(parents=True, exist_ok=True)
    tiles, index = [], {}
    for n, e in enumerate(archived(root, region.camera_id)):
        f = middle_frame(e)
        img = cv2.imread(str(f)) if f else None
        if img is None:
            continue
        c = region.crop(img)
        c = cv2.resize(c, (240, int(240 * c.shape[0] / c.shape[1])))
        cv2.putText(c, str(n), (3, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
        tiles.append(c)
        index[n] = e.name
    for p in range(0, len(tiles), 80):
        page = tiles[p:p + 80]
        page += [np.zeros_like(page[0])] * (-len(page) % 10)
        cv2.imwrite(str(args.out / f"sheet-{p // 80}.jpg"),
                    cv2.vconcat([cv2.hconcat(page[r:r + 10]) for r in range(0, len(page), 10)]))
    (args.out / "index.json").write_text(json.dumps(index, indent=1))
    print(f"{len(tiles)} event(s) -> {args.out}")


def cmd_import(region: Region, root: Path, args: argparse.Namespace) -> None:
    labels = json.loads(args.labels.read_text())
    out = dataset_dir(region)
    out.mkdir(parents=True, exist_ok=True)
    store = out / "labels.json"
    merged = json.loads(store.read_text()) if store.is_file() else {}
    events = {e.name: e for e in archived(root, region.camera_id)}
    missing = 0
    for key, lab in labels.items():
        f = middle_frame(events[key]) if key in events else None
        img = cv2.imread(str(f)) if f else None
        if img is None:
            missing += 1
            continue
        cv2.imwrite(str(out / f"{key}.png"), region.crop(img))
        merged[key] = {"occupied": bool(lab["occupied"]), "visit": lab.get("visit"), "view": list(region.view)}
    store.write_text(json.dumps(merged, indent=1, sort_keys=True))
    print(f"stored {len(labels) - missing} crop(s), {missing} no longer in the archive; {len(merged)} total in {out}")


def cmd_fit(region: Region, checker: RegionChecker, args: argparse.Namespace) -> None:
    out = dataset_dir(region)
    labels: dict[str, Any] = json.loads((out / "labels.json").read_text())
    keys = sorted(labels)
    if stale := [k for k in keys if labels[k]["view"] != list(region.view)]:
        sys.exit(f"{len(stale)} stored crop(s) used a different `view`; re-import them before fitting")
    y = np.array([labels[k]["occupied"] for k in keys])
    g = np.array(nearest_visits(y.tolist(), [labels[k]["visit"] for k in keys]))
    feats = [checker.features(region, cv2.imread(str(out / f"{k}.png"))) for k in keys]
    model, hit = fit_model(np.array([f[0] for f in feats]), np.array([f[1] for f in feats]), y, g, args.false_alarms)
    assert region.model is not None
    model.save(region.model)
    print(f"{len(keys)} events, {y.sum()} occupied over {len(np.unique(g))} visits\n"
          f"held out by visit: caught {hit[y].sum()}/{y.sum()}, false alarms {hit[~y].sum()}/{(~y).sum()}")
    for v in np.unique(g):
        m = (g == v) & y
        print(f"  visit {v} ({keys[int(np.flatnonzero(m)[0])].split('__')[1]}): {hit[m].sum()}/{m.sum()}")
    print(f"wrote {region.model}")


def cmd_score(region: Region, checker: RegionChecker, root: Path, args: argparse.Namespace) -> None:
    since = parse_timestamp(args.since) if args.since else None
    for e in archived(root, region.camera_id):
        d = json.loads((e / "event.json").read_text())
        if since and parse_timestamp(d["timestamp"]) < since:
            continue
        r = checker.check(region.camera_id, sorted(e.glob("frame-*.jpg")))
        if r:
            print(json.dumps({"key": e.name, "live": (d.get("local") or {}).get("outcome"), **r.to_dict()}))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("sheets", "import", "fit", "score"):
        s = sub.add_parser(name)
        s.add_argument("camera")
        s.add_argument("region")
        s.add_argument("--settings", type=Path, help="settings.yaml to read (default: the live one)")
        if name == "sheets":
            s.add_argument("--out", type=Path, required=True)
        elif name == "import":
            s.add_argument("labels", type=Path)
        elif name == "fit":
            s.add_argument("--false-alarms", type=float, default=0.10)
        else:
            s.add_argument("--since")
    args = p.parse_args()
    if args.settings:
        os.environ["ANIMAL_TRACKER_SETTINGS"] = str(args.settings.resolve())

    from src.api import load_settings
    from src.pipeline import reference_dir, staging_dirs

    settings = load_settings()
    cam = normalize_camera_id(args.camera)
    region = next((r for r in regions_from_settings(settings, require_enabled=False)
                   if r.camera_id == cam and r.name == args.region), None)
    if region is None:
        sys.exit(f"no region {cam}/{args.region} under detector.regions.cameras in settings.yaml")
    root = staging_dirs(settings).root
    if args.cmd == "sheets":
        return cmd_sheets(region, root, args)
    if args.cmd == "import":
        return cmd_import(region, root, args)
    det = LocalDetector(LocalSettings.from_settings(settings), reference_dir(settings), root / "gallery.pt")
    if not det.load():
        sys.exit(f"local detector unavailable: {det._load_error}")
    checker = RegionChecker([region], det.embed)
    if args.cmd == "fit":
        cmd_fit(region, checker, args)
    else:
        cmd_score(region, checker, root, args)


if __name__ == "__main__":
    main()
