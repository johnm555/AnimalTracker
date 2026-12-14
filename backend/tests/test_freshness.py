"""Poller freshness in /healthz: a live process is not proof of a live poll loop."""

from datetime import timedelta

import pytest

from src.db import Database
from src.observation import Observation, utcnow
from src.pipeline import PipelineSettings


def db_with_event(tmp_path, age_minutes):
    db = Database(tmp_path / "t.db")
    ts = utcnow() - timedelta(minutes=age_minutes)

    class E:
        device_id, event_id, camera_id = "d1", "e1", "side-deck"
        timestamp = ts

    db.mark_event(E(), "analyzed")
    return db


def test_last_event_at_reads_the_database_not_a_counter(tmp_path):
    db = db_with_event(tmp_path, 5)
    out = db.last_event_at()
    assert out["last_event_at"] is not None
    assert out["database"].endswith("t.db")


def test_it_names_the_database_it_read(tmp_path):
    """The failure this guards against is reading a different DB than the service writes."""
    db = Database(tmp_path / "somewhere-else.db")
    assert db.last_event_at()["database"].endswith("somewhere-else.db")


def test_empty_database_reports_no_event_rather_than_crashing(tmp_path):
    out = Database(tmp_path / "t.db").last_event_at()
    assert out["last_event_at"] is None and out["last_observation_at"] is None


def test_observation_timestamp_is_reported_separately(tmp_path):
    db = db_with_event(tmp_path, 5)
    assert db.last_event_at()["last_observation_at"] is None
    db.insert_observation(Observation(camera_id="side-deck", timestamp=utcnow(),
                                      winston_probability=0.9, animal_present=True))
    assert db.last_event_at()["last_observation_at"] is not None


# --------------------------------------------------------------------------- #
# the threshold
# --------------------------------------------------------------------------- #

def test_default_threshold_is_six_hours():
    """Cameras are routinely quiet for over an hour (41 of 6801 measured gaps;
    the longest normal lull was 9 hours), so the default must not fire on them."""
    assert PipelineSettings.from_dict({}).stale_after_minutes == 360.0


def test_threshold_is_configurable():
    assert PipelineSettings.from_dict({"stale_after_minutes": 60}).stale_after_minutes == 60.0


# --------------------------------------------------------------------------- #
# /healthz
# --------------------------------------------------------------------------- #

def health(tmp_path, topology, age_minutes, stale_after=360.0, with_event=True):
    from fastapi.testclient import TestClient
    from src.api import AppContext, create_app
    from src.notification import LogSender, NotificationPolicy, NotificationService, PolicyConfig
    from src.state_machine import LocationTracker, TrackerConfig

    db = db_with_event(tmp_path, age_minutes) if with_event else Database(tmp_path / "t.db")
    settings = {"staging": {"path": str(tmp_path / "staging")},
                "storage": {"max_storage_gb": 100},
                "pipeline": {"enabled": True, "stale_after_minutes": stale_after}}
    tracker = LocationTracker(topology, TrackerConfig())
    notifier = NotificationService(NotificationPolicy(PolicyConfig()), LogSender(), db)
    ctx = AppContext(settings, topology, db, tracker, notifier)
    with TestClient(create_app(ctx)) as c:
        return c.get("/healthz").json()


def test_a_fresh_poller_is_not_stale(tmp_path, topology):
    out = health(tmp_path, topology, age_minutes=5)
    f = out["freshness"]
    assert f["stale"] is False
    assert f["minutes_since_last_event"] < 10
    assert out["status"] == "ok"


def test_a_long_silence_degrades_the_service(tmp_path, topology):
    out = health(tmp_path, topology, age_minutes=60 * 24 * 8)          # an eight-day silence
    assert out["freshness"]["stale"] is True
    assert out["status"] == "degraded"
    assert out["freshness"]["minutes_since_last_event"] > 11000


def test_a_normal_lull_is_not_an_outage(tmp_path, topology):
    """A 2-hour quiet spell is ordinary; the default must not call it degraded,
    while an owner who opts into a 60-minute threshold gets exactly that."""
    out = health(tmp_path, topology, age_minutes=120)
    assert out["freshness"]["stale"] is False and out["status"] == "ok"
    assert health(tmp_path, topology, age_minutes=120, stale_after=60)["freshness"]["stale"] is True


def test_never_polled_with_no_poller_is_not_stale(tmp_path, topology):
    """A fresh install whose poller has not started yet has nothing to be stale about."""
    out = health(tmp_path, topology, age_minutes=0, with_event=False)
    assert out["freshness"]["last_event_at"] is None
    assert out["freshness"]["stale"] is False


def test_the_threshold_is_respected(tmp_path, topology):
    assert health(tmp_path, topology, age_minutes=90, stale_after=60)["freshness"]["stale"] is True
    assert health(tmp_path, topology, age_minutes=90, stale_after=180)["freshness"]["stale"] is False


def test_healthz_reports_which_database_it_read(tmp_path, topology):
    assert health(tmp_path, topology, age_minutes=5)["freshness"]["database"].endswith("t.db")
