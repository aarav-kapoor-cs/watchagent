"""Event deduplication tests.

The challenge requires that a condition which stays true across poll cycles is
not re-fired forever. Identical events (same city, type, field, observed_at) are
suppressed by a UNIQUE constraint at the storage layer.
"""
from __future__ import annotations

from unittest.mock import patch

from app.poller import Poller
from app.storage import Storage


def _event(observed_at="2026-06-02T14:00"):
    return {
        "city": "Ottawa",
        "event_type": "anomaly",
        "field": "temperature",
        "severity": "moderate",
        "value": 31.0,
        "summary": "temperature unusually above recent average",
        "reason": "test event",
        "observed_at": observed_at,
        "created_at": "2026-06-02T14:01:00+00:00",
        "reading_id": 1,
    }


def test_identical_event_stored_once(tmp_path):
    storage = Storage(path=str(tmp_path / "e.db"))
    assert storage.insert_event(_event()) is True
    assert storage.insert_event(_event()) is False  # suppressed
    assert storage.count_events() == 1


def test_new_timestamp_is_not_suppressed(tmp_path):
    storage = Storage(path=str(tmp_path / "e.db"))
    storage.insert_event(_event(observed_at="2026-06-02T14:00"))
    storage.insert_event(_event(observed_at="2026-06-02T15:00"))
    assert storage.count_events() == 2


def test_severity_escalation_is_not_suppressed(tmp_path):
    """A more severe event at the same timestamp is a real change, not a repeat.

    An identical-but-escalated condition (same city/type/field/observed_at, but
    severity moderate -> severe) must still be stored. Dropping it would lose
    exactly the escalation an operator most needs to see.
    """
    storage = Storage(path=str(tmp_path / "e.db"))
    moderate = _event()
    severe = _event()
    severe["severity"] = "severe"
    assert storage.insert_event(moderate) is True
    assert storage.insert_event(severe) is True  # escalation kept
    # A true repeat of the severe event is still suppressed.
    assert storage.insert_event(dict(severe)) is False
    stored = storage.recent_events("Ottawa", 50)
    assert {e["severity"] for e in stored} == {"moderate", "severe"}
    assert storage.count_events() == 2


def _hot_then_cold(city_name: str):
    """A reading guaranteed to trip the cross-city spread detector."""
    temps = {"Ottawa": 34.0, "Toronto": 30.0, "Vancouver": 8.0}
    return {
        "city": city_name,
        "latitude": 0.0,
        "longitude": 0.0,
        "observed_at": "2026-06-02T14:00",
        "temperature": temps[city_name],
        "apparent_temp": temps[city_name] - 1,
        "precipitation": 0.0,
        "wind_speed": 10.0,
        "weather_code": 1,
        "fetched_at": "2026-06-02T14:01:00+00:00",
    }


def test_cross_city_event_not_repeated_across_cycles(tmp_path):
    """Same readings on two cycles must not store the spread event twice."""
    storage = Storage(path=str(tmp_path / "x.db"))
    poller = Poller(storage)
    with patch("app.poller.fetch_current", side_effect=lambda c: _hot_then_cold(c.name)):
        poller.poll_once()
        poller.poll_once()
    spread = [e for e in storage.recent_events(None, 50)
              if e["event_type"] == "cross_city_spread"]
    assert len(spread) == 1


def _cross_city_reading(city_name, temp, observed_at):
    return {
        "city": city_name,
        "latitude": 0.0,
        "longitude": 0.0,
        "observed_at": observed_at,
        "temperature": temp,
        "apparent_temp": temp - 1,
        "precipitation": 0.0,
        "wind_speed": 10.0,
        "weather_code": 1,
        "fetched_at": "2026-06-02T14:01:00+00:00",
    }


def test_cross_city_severity_escalation_surfaces(tmp_path):
    """A spread escalating moderate -> severe within one window must surface.

    Ottawa holds the latest observed timestamp (so the cross-city event's
    ``observed_at`` is pinned to it) while Vancouver gets a new, sharply colder
    reading on the second cycle, pushing the spread from moderate into severe.
    The severe event shares every pre-fix dedup key with the moderate one, so it
    was silently dropped; it must now be stored.
    """
    storage = Storage(path=str(tmp_path / "esc.db"))
    poller = Poller(storage)

    cycle = {"n": 0}

    def fake_fetch(city):
        if city.name == "Ottawa":
            return _cross_city_reading("Ottawa", 30.0, "2026-06-02T15:00")
        if city.name == "Toronto":
            return _cross_city_reading("Toronto", 28.0, "2026-06-02T15:00")
        # Vancouver: earlier timestamp, advances + cools sharply on cycle 2.
        van = [(12.0, "2026-06-02T12:00"), (3.0, "2026-06-02T13:00")]
        return _cross_city_reading("Vancouver", *van[cycle["n"]])

    with patch("app.poller.fetch_current", side_effect=fake_fetch):
        cycle["n"] = 0
        poller.poll_once()  # spread 18 -> moderate
        cycle["n"] = 1
        poller.poll_once()  # spread 27 -> severe (same pinned observed_at)

    spread = [e for e in storage.recent_events(None, 50)
              if e["event_type"] == "cross_city_spread"]
    severities = {e["severity"] for e in spread}
    assert "severe" in severities, f"severe spread was dropped: {spread}"
    assert len(spread) == 2
