"""Sound evidence for action rules: Apple's built-in sound classifier on a clip.

`SoundLabels` builds `macos/SoundLabels/main.swift` once with `swiftc` into
`DATA_DIR/bin/sound-labels` (rebuilt when the source is newer) and runs it on
a Ring clip's audio. SoundAnalysis `.version1` knows ~300 sounds, including
bell, chime and dog_bark, with no model to download or train.

Measured on the deployment Mac (2026-12-14): every camera records 48 kHz AAC;
the camera that sees a door with bells heard bell/chime ≥ 0.5 in 9 of its
last 40 clips. The bells also ring when a person opens that door, which is
why actions.py never treats sound alone as a confirmed bell ring. The helper
listens in 1 s windows: with the default ~3 s the same jingle came out as
glass_clink / cutlery_silverware. glass_clink is deliberately not a bell
sound: the food-bowl camera hears it from the bowls in 1 of 5 clips.
"""

from __future__ import annotations

import json
import logging
import platform
import shutil
import subprocess
from pathlib import Path

from . import paths
from .actions import SoundHit

log = logging.getLogger(__name__)

SOURCE = paths.BACKEND_DIR.parent / "macos" / "SoundLabels" / "main.swift"


class SoundLabels:
    def __init__(self, min_confidence: float = 0.3, binary: Path | None = None,
                 source: Path = SOURCE, timeout: float = 60.0) -> None:
        self.min_confidence = min_confidence
        self.binary = binary or paths.data_dir() / "bin" / "sound-labels"
        self.source = source
        self.timeout = timeout

    @staticmethod
    def available() -> bool:
        return platform.system() == "Darwin" and shutil.which("swiftc") is not None and SOURCE.exists()

    def ensure_built(self) -> Path:
        stale = (not self.binary.exists()
                 or self.binary.stat().st_mtime < self.source.stat().st_mtime)
        if stale:
            self.binary.parent.mkdir(parents=True, exist_ok=True)
            log.info("building %s", self.binary)
            subprocess.run(["swiftc", "-O", str(self.source), "-o", str(self.binary)],
                           check=True, capture_output=True, text=True, timeout=300)
        return self.binary

    def read(self, clip: Path) -> list[SoundHit]:
        out = subprocess.run([str(self.ensure_built()), str(clip), str(self.min_confidence)],
                             capture_output=True, text=True, timeout=self.timeout)
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip() or f"sound-labels exited {out.returncode}")
        return parse_hits(out.stdout)


def parse_hits(text: str) -> list[SoundHit]:
    return [SoundHit(str(h["label"]), float(h["confidence"]), float(h["t"]))
            for h in json.loads(text or "[]")]
