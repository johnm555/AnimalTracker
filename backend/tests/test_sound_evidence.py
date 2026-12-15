"""Sound evidence: the SoundAnalysis helper's output becomes SoundHits."""

import os
import stat

import pytest

from src.sound_evidence import SOURCE, SoundLabels, parse_hits


def test_parse_hits():
    hits = parse_hits('[{"label": "chime", "confidence": 0.93, "t": 2.5}, {"label": "dog", "confidence": 0.4, "t": 0}]')
    assert [(h.label, h.confidence, h.t) for h in hits] == [("chime", 0.93, 2.5), ("dog", 0.4, 0.0)]
    assert parse_hits("") == []


def fake_binary(tmp_path, body):
    b = tmp_path / "sound-labels"
    b.write_text("#!/bin/sh\n" + body)
    b.chmod(b.stat().st_mode | stat.S_IEXEC)
    src = tmp_path / "main.swift"
    src.write_text("// source")
    os.utime(src, (1, 1))  # older than the binary: no rebuild
    return b, src


def test_read_runs_the_helper_with_the_threshold(tmp_path):
    b, src = fake_binary(tmp_path, 'echo "[{\\"label\\": \\"bell\\", \\"confidence\\": $2, \\"t\\": 1}]"\n')
    hits = SoundLabels(min_confidence=0.6, binary=b, source=src).read(tmp_path / "clip.mp4")
    assert [(h.label, h.confidence) for h in hits] == [("bell", 0.6)]


def test_helper_failure_raises_with_its_message(tmp_path):
    b, src = fake_binary(tmp_path, 'echo "no audio track" >&2; exit 1\n')
    with pytest.raises(RuntimeError, match="no audio track"):
        SoundLabels(binary=b, source=src).read(tmp_path / "clip.mp4")


@pytest.mark.skipif(not SoundLabels.available(), reason="needs macOS and swiftc")
def test_swift_helper_compiles(tmp_path):  # pragma: no cover - macOS only
    binary = SoundLabels(binary=tmp_path / "sound-labels", source=SOURCE).ensure_built()
    assert binary.exists()
