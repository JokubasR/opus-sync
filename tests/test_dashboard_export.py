import json
from datetime import UTC, datetime, timedelta

import pytest

from opus import dashboard_export as dashboard

NOW = datetime(2026, 12, 30, 13, 40, tzinfo=UTC)
NEXT = NOW + timedelta(minutes=13, microseconds=30634)
UNKNOWN = {"timer": "unknown", "job": "unknown", "next": None}


def write_state(tmp_path, **changes):
    path = tmp_path / "schedule.json"
    values = {
        "checked": int(NOW.timestamp()),
        "timer": "active",
        "job": "inactive",
        "next_us": int(NEXT.timestamp() * 1_000_000),
        **changes,
    }
    path.write_text(json.dumps(values))
    return path


def test_scheduler_converts_systemd_microseconds_to_utc(tmp_path):
    path = write_state(tmp_path)
    assert dashboard.schedule(path, NOW) == {
        "timer": "active",
        "job": "idle",
        "next": NEXT.isoformat(),
    }
    assert dashboard.schedule(path, NOW + timedelta(seconds=101)) == UNKNOWN


@pytest.mark.parametrize(
    "values",
    [
        {"timer": "private text"},
        {"job": "private text"},
        {"checked": NOW.timestamp() + 120},
        {"checked": int(NOW.timestamp()) + 120},
        {"next_us": -1000},
        {"next_us": True},
        {"next_us": "tomorrow"},
        {"next_us": 10**80},
    ],
)
def test_invalid_or_future_state_never_leaks_into_response(tmp_path, values):
    assert dashboard.schedule(write_state(tmp_path, **values), NOW) == UNKNOWN


def test_missing_or_unreadable_schedule_falls_back_to_unknown(tmp_path):
    path = tmp_path / "schedule.json"
    assert dashboard.schedule(path, NOW) == UNKNOWN
    for raw in (b"[]", b"{}", b"{", b"\xff"):
        path.write_bytes(raw)
        assert dashboard.schedule(path, NOW) == UNKNOWN


def test_timer_stopped_suppresses_previously_scheduled_time(tmp_path):
    state = dashboard.schedule(write_state(tmp_path, timer="inactive"), NOW)
    assert state == {"timer": "stopped", "job": "idle", "next": None}


def test_in_progress_job_can_have_no_next_timestamp(tmp_path):
    state = dashboard.schedule(write_state(tmp_path, job="activating", next_us=None), NOW)
    assert state == {"timer": "active", "job": "running", "next": None}


def live_run(**changes):
    return {"mode": "apply", "status": "unchanged", "started": NOW.isoformat(), **changes}


@pytest.mark.parametrize(
    ("updates", "level", "message"),
    [
        ({}, "healthy", ""),
        ({"timer": "stopped"}, "error", "timer is stopped"),
        ({"job": "failed"}, "error", "service failed"),
        ({"job": "running", "pending": 1}, "running", "in progress"),
        ({"pending": 3}, "warning", "awaiting verification"),
        ({"cooldown_until": NEXT.isoformat()}, "warning", "Spotify"),
        (UNKNOWN, "warning", "scheduler"),
        ({"next": None}, "warning", "next sync"),
        ({"runs": [{"mode": "preview", "status": "preview"}]}, "waiting", "first live sync"),
        (
            {"runs": [live_run(started=(NOW - timedelta(minutes=46)).isoformat())]},
            "warning",
            "45 minutes",
        ),
        (
            {"runs": [{"mode": "preview", "status": "failed"}, live_run()]},
            "healthy",
            "",
        ),
    ],
)
def test_health_states(updates, level, message):
    data = {
        "timer": "active",
        "job": "idle",
        "next": NEXT.isoformat(),
        "runs": [live_run()],
        "cooldown_until": None,
        "pending": 0,
        **updates,
    }
    result, explanation = dashboard.health(data, NOW)
    assert result == level
    assert message in explanation


@pytest.mark.parametrize("status", ["failed", "blocked"])
def test_failed_apply_reason_takes_priority_over_preview_and_pending(tmp_path, monkeypatch, status):
    summary = {
        "runs": [
            {"mode": "preview", "status": "preview"},
            live_run(status=status, reason="Verification failed."),
            live_run(),
        ],
        "pending": 250,
        "cooldown_until": None,
    }
    monkeypatch.setattr(dashboard, "load_data", lambda path: summary.copy())
    state = write_state(tmp_path, checked=int(datetime.now(UTC).timestamp()), job="failed")
    data = dashboard.collect(tmp_path / "db", state)
    assert data["health"] == "error"
    assert data["message"] == "Verification failed."
    assert data["job"] == "failed"
    assert data["pending"] == 250
    assert datetime.fromisoformat(data["generated"]).tzinfo == UTC
