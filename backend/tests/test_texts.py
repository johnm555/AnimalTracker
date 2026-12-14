"""Owner-facing text copy: short, plain place names, a clock time, no guesses."""

from datetime import datetime, timedelta, timezone

from src.notification import (NORMAL, IMessageSender, NotificationDecision, NotificationPolicy,
                              PolicyConfig, labels_from_topology, local_clock)
from src.state_machine import Topology, TransitionEvent

T0 = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)


def move(frm, to, seconds):
    return TransitionEvent(from_zone=frm, to_zone=to, arrived_at=T0 + timedelta(seconds=seconds),
                           confidence=0.6)


def steps(*events):
    return [(e, NotificationDecision(NORMAL, "", "")) for e in events]


def sender(**kw):
    return IMessageSender("owner@example.invalid", animal_name="Max", **kw)


def test_local_clock_is_a_12_hour_time():
    text = local_clock(T0)
    assert text.endswith(("AM", "PM")) and ":" in text


def test_settled_text_names_the_place_and_time_without_confidence():
    text = sender().journey_text(steps(move("kitchen", "back-deck", 0)))
    assert text.startswith("🐾 Max settled in the back deck · ")
    assert "from the kitchen" in text
    assert "%" not in text and "confidence" not in text


def test_multi_step_journey_lists_the_stops_in_between():
    text = sender().journey_text(steps(move("kitchen", "living-room", 0),
                                       move("living-room", "back-deck", 600)))
    assert "settled in the back deck" in text
    assert "via the living room" in text


def test_quick_back_and_forth_is_dropped():
    s = sender(bounce_seconds=120)
    # kitchen → deck → kitchen in 20 s is edge jitter: nothing changed, no text.
    assert s.journey_text(steps(move("kitchen", "back-deck", 0), move("back-deck", "kitchen", 20))) is None
    # The bounce is removed but the real move after it is kept.
    text = s.journey_text(steps(move("kitchen", "back-deck", 0), move("back-deck", "kitchen", 20),
                                move("kitchen", "living-room", 400)))
    assert "settled in the living room" in text and "back deck" not in text


def test_slow_return_trip_is_a_real_trip():
    text = sender(bounce_seconds=120).journey_text(
        steps(move("kitchen", "back-deck", 0), move("back-deck", "yard", 300)))
    assert "settled in the yard" in text


def test_camera_is_named_when_known():
    s = sender()
    e = move("kitchen", "back-deck", 0)
    text = s.journey_text(steps(e), {id(e): "deck-cam"})
    assert text.endswith("seen on deck cam")


def test_zone_labels_override_ids():
    text = sender(zone_labels={"back-deck": "deck by the BBQ"}).journey_text(steps(move("kitchen", "back-deck", 0)))
    assert "settled in the deck by the BBQ" in text


def test_policy_copy_has_no_street_warning_and_names_the_camera():
    policy = NotificationPolicy(PolicyConfig(animal_name="Max", high_priority_zones=("front-door",)))
    d = policy.decide(move("kitchen", "front-door", 0), camera_id="door-cam")
    assert d.title == "Max is in the front door"
    assert d.body.startswith("From the kitchen · ") and d.body.endswith("seen on door cam")
    assert "street" not in d.body.lower()


def test_labels_come_from_topology_descriptions():
    topo = Topology.from_dict({"zones": {
        "back-deck": {"cameras": ["deck-cam"], "description": "Back deck",
                      "neighbors": {"tv-room": {"min_seconds": 0, "max_seconds": 30}}},
        "tv-room": {"cameras": ["tv-cam"], "description": "TV room"},
    }})
    assert labels_from_topology(topo) == {"back-deck": "back deck", "tv-room": "TV room"}


def test_service_puts_the_confirming_camera_in_payload_and_text(tmp_path):
    from src.db import Database
    from src.notification import LogSender, NotificationService
    from src.observation import Observation

    db = Database(tmp_path / "t.db")
    obs = Observation(camera_id="deck-cam", timestamp=T0, winston_probability=0.9, animal_present=True)
    db.insert_observation(obs)
    sent = []

    class Capture(LogSender):
        def send(self, payload, decision):
            sent.append((payload, decision))

    service = NotificationService(NotificationPolicy(PolicyConfig(animal_name="Max")), Capture(), db)
    event = move("kitchen", "back-deck", 0)
    event.observation_ids = [obs.id]
    service.handle_transition(event, now=T0)
    payload, decision = sent[0]
    assert payload["winston"]["camera_id"] == "deck-cam"
    assert decision.body.endswith("seen on deck cam")
    db.close()
