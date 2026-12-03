# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from cyberbrain.dreaming import scheduler


def test_parse_time_accepts_iso_seconds_and_milliseconds() -> None:
    expected = datetime(2026, 9, 7, 0, 0, tzinfo=UTC)

    assert scheduler.parse_time(expected) == expected
    assert scheduler.parse_time("2026-09-07T00:00:00Z") == expected
    assert scheduler.parse_time(expected.timestamp()) == expected
    assert scheduler.parse_time(expected.timestamp() * 1000) == expected
    assert scheduler.parse_time("not-a-time") is None


def test_collect_candidates_groups_sessions_and_counts_topics() -> None:
    points = [
        {
            "payload": {
                "session_id": "session-b",
                "event_time": "2026-09-06T23:00:00Z",
                "topic": "routing",
                "project": "CyberBrain",
            }
        },
        {
            "payload": {
                "session_id": "session-b",
                "event_time": "2026-09-06T23:30:00Z",
                "topic": "routing",
                "project": "CyberBrain",
            }
        },
        {
            "payload": {
                "session_id": "session-b",
                "event_time": "2026-09-06T23:20:00Z",
                "topic": "scheduler",
                "project": "CyberBrain",
            }
        },
        {
            "payload": {
                "session_id": "",
                "event_time": "2026-09-06T23:50:00Z",
            }
        },
    ]

    candidates = scheduler.collect_candidates(points)

    candidate = candidates["session-b"]
    assert candidate.episode_count == 3
    assert candidate.latest_event == datetime(2026, 9, 6, 23, 30, tzinfo=UTC)
    assert candidate.topics == Counter({"routing": 2, "scheduler": 1})
    assert candidate.projects == Counter({"CyberBrain": 3})


def test_top_values_is_frequency_then_casefold_deterministic() -> None:
    counter = Counter({"zeta": 2, "Alpha": 2, "beta": 1})

    assert scheduler.top_values(counter, 2) == ["Alpha", "zeta"]
    assert scheduler.top_values(counter, 0) == []

    with pytest.raises(ValueError, match="limit"):
        scheduler.top_values(counter, -1)


def test_parse_schedule_and_next_run_are_utc_safe() -> None:
    assert scheduler.parse_schedule("23:50") == (23, 50)

    before = datetime(2026, 9, 6, 22, 0, tzinfo=UTC)
    assert scheduler.next_run(before, 23, 50) == datetime(
        2026, 9, 6, 23, 50, tzinfo=UTC
    )

    after = datetime(2026, 9, 6, 23, 55, tzinfo=UTC)
    assert scheduler.next_run(after, 23, 50) == datetime(
        2026, 9, 7, 23, 50, tzinfo=UTC
    )

    with pytest.raises(ValueError):
        scheduler.parse_schedule("25:00")
    with pytest.raises(ValueError):
        scheduler.next_run(before, 24, 0)


def test_run_once_dry_run_never_enqueues(tmp_path, monkeypatch) -> None:
    old = datetime.now(UTC) - timedelta(hours=2)
    points = [
        {
            "payload": {
                "session_id": "session-dry",
                "event_time": old.isoformat(),
                "topic": "release",
                "project": "CyberBrain",
                "dream_status": "pending",
            }
        }
    ]
    monkeypatch.setattr(scheduler, "qdrant_scroll_pending", lambda: points)
    monkeypatch.setenv(
        "CYBERBRAIN_DREAM_QUEUE_DB",
        str(tmp_path / "dream_queue.sqlite"),
    )
    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_QUIET_MINUTES", "60")

    summary = scheduler.run_once(dry_run=True)

    assert summary["eligible_sessions"] == 1
    assert summary["enqueued_sessions"] == 0

    queue = scheduler.DreamQueue(tmp_path / "dream_queue.sqlite")
    with pytest.raises(KeyError):
        queue.get_by_session("session-dry")


def test_run_once_enqueues_once_and_then_skips_existing(tmp_path, monkeypatch) -> None:
    old = datetime.now(UTC) - timedelta(hours=2)
    points = [
        {
            "payload": {
                "session_id": "session-once",
                "event_time": old.isoformat(),
                "topic": "routing",
                "project": "CyberBrain",
                "dream_status": "pending",
            }
        }
    ]
    monkeypatch.setattr(scheduler, "qdrant_scroll_pending", lambda: points)
    queue_path = tmp_path / "dream_queue.sqlite"
    monkeypatch.setenv("CYBERBRAIN_DREAM_QUEUE_DB", str(queue_path))
    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_QUIET_MINUTES", "60")

    first = scheduler.run_once(dry_run=False)
    second = scheduler.run_once(dry_run=False)

    assert first["enqueued_sessions"] == 1
    assert second["enqueued_sessions"] == 0
    assert second["skipped_existing_jobs"] == 1

    job = scheduler.DreamQueue(queue_path).get_by_session("session-once")
    assert job.topics == ["routing"]


def test_scheduler_requeues_completed_session_with_new_pending_evidence(tmp_path, monkeypatch):
    points = [{"payload": {
        "session_id": "resumed", "event_time": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
        "topic": "new-topic", "project": "CyberBrain", "dream_status": "pending",
    }}]
    monkeypatch.setattr(scheduler, "qdrant_scroll_pending", lambda: points)
    queue_path = tmp_path / "queue.sqlite"
    monkeypatch.setenv("CYBERBRAIN_DREAM_QUEUE_DB", str(queue_path))
    scheduler.run_once()
    queue = scheduler.DreamQueue(queue_path)
    job = queue.get_by_session("resumed")
    assert queue.mark_processing(job.id)
    queue.mark_processed(job.id)

    assert scheduler.run_once(dry_run=True)["eligible_sessions"] == 1
    assert queue.get_by_session("resumed").status == "processed"
    assert scheduler.run_once()["enqueued_sessions"] == 1
    requeued = queue.get_by_session("resumed")
    assert requeued.status == "pending"
    assert requeued.attempt_count == 0
    assert scheduler.run_once()["skipped_existing_jobs"] == 1


def test_scheduler_bounds_backlog_enqueue_and_continues_next_run(tmp_path, monkeypatch):
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    points = [
        {"payload": {"session_id": name, "event_time": old}}
        for name in ("session-a", "session-b")
    ]
    monkeypatch.setattr(scheduler, "qdrant_scroll_pending", lambda: points)
    monkeypatch.setenv("CYBERBRAIN_DREAM_QUEUE_DB", str(tmp_path / "queue.sqlite"))
    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS", "1")
    dry = scheduler.run_once(dry_run=True)
    assert (dry["eligible_sessions"], dry["selected_sessions"], dry["deferred_capacity"]) == (
        2, 1, 1,
    )
    first = scheduler.run_once()
    assert first["enqueued_sessions"] == 1
    assert first["deferred_capacity"] == 1
    second = scheduler.run_once()
    assert second["enqueued_sessions"] == 1
    assert second["skipped_existing_jobs"] == 1


def _session_points(session_id, *, hours_ago=2, topic="routing"):
    return [
        {
            "payload": {
                "session_id": session_id,
                "event_time": (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat(),
                "topic": topic,
                "project": "CyberBrain",
                "dream_status": "pending",
            }
        }
    ]


def _mark_processed(queue, session_id):
    job = queue.get_by_session(session_id)
    assert queue.mark_processing(job.id)
    queue.mark_processed(job.id)


def test_scheduler_refuses_requeue_after_three_requeues(tmp_path, monkeypatch):
    points = _session_points("resumed")
    monkeypatch.setattr(scheduler, "qdrant_scroll_pending", lambda: points)
    queue_path = tmp_path / "queue.sqlite"
    monkeypatch.setenv("CYBERBRAIN_DREAM_QUEUE_DB", str(queue_path))
    scheduler.run_once()
    queue = scheduler.DreamQueue(queue_path)
    _mark_processed(queue, "resumed")
    # Requeue 1 stores the new topics from this night's scan.
    points[0]["payload"]["topic"] = "new-topic"
    assert scheduler.run_once()["enqueued_sessions"] == 1
    requeued = queue.get_by_session("resumed")
    assert requeued.status == "pending"
    assert requeued.topics == ["new-topic"]
    assert requeued.requeue_count == 1
    _mark_processed(queue, "resumed")
    assert scheduler.run_once()["enqueued_sessions"] == 1
    assert queue.get_by_session("resumed").requeue_count == 2
    _mark_processed(queue, "resumed")
    assert scheduler.run_once()["enqueued_sessions"] == 1
    assert queue.get_by_session("resumed").requeue_count == 3
    _mark_processed(queue, "resumed")
    capped = scheduler.run_once()
    assert capped["enqueued_sessions"] == 0
    # A refused requeue must not burn the night's slot.
    assert capped["selected_sessions"] == 0
    job = queue.get_by_session("resumed")
    # The capped job leaves the eligible set as an explicit terminal status
    # instead of staying 'processed' and being retried every night.
    assert job.status == "requeue_exhausted"
    assert job.requeue_count == 3
    assert job.last_error is not None
    assert "requeue_cap_reached" in job.last_error
    # Terminal jobs are inspectable but no longer eligible.
    final = scheduler.run_once()
    assert final["enqueued_sessions"] == 0
    assert final["eligible_sessions"] == 0
    assert final["skipped_existing_jobs"] == 1


def test_scheduler_cap_reached_session_does_not_starve_fresh_session(tmp_path, monkeypatch):
    old = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
    monkeypatch.setattr(
        scheduler,
        "qdrant_scroll_pending",
        lambda: [
            {"payload": {"session_id": "capped", "event_time": old}},
            {
                "payload": {
                    "session_id": "fresh",
                    "event_time": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
                }
            },
        ],
    )
    queue_path = tmp_path / "queue.sqlite"
    monkeypatch.setenv("CYBERBRAIN_DREAM_QUEUE_DB", str(queue_path))
    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS", "1")
    queue = scheduler.DreamQueue(queue_path)
    job = queue.enqueue("capped", ["old-topic"])
    for _ in range(scheduler.DreamQueue.MAX_REQUEUE_COUNT):
        assert queue.mark_processing(job.id) is True
        queue.mark_processed(job.id)
        assert (
            queue.requeue_processed("capped", ["old-topic"], authority_json=job.authority_json)
            is True
        )
    assert queue.mark_processing(job.id) is True
    queue.mark_processed(job.id)

    # "capped" sorts first (oldest evidence) and refuses its requeue; the slot
    # must go to "fresh" instead of being consumed by the refusal.
    summary = scheduler.run_once()

    assert summary["enqueued_sessions"] == 1
    assert summary["selected_sessions"] == 1
    assert summary["deferred_capacity"] == 0
    assert queue.get_by_session("capped").status == "requeue_exhausted"
    assert queue.get_by_session("fresh").status == "pending"


def test_scheduler_requeue_scope_mismatch_returns_false(tmp_path):
    from cyberbrain.tenancy import (
        DeploymentMode,
        IdentityScope,
        OperationClass,
        authority_for_authenticated_scope,
    )
    from cyberbrain.tenancy.durable import authority_snapshot

    queue = scheduler.DreamQueue(tmp_path / "queue.sqlite")
    job = queue.enqueue("session-x", ["routing"])
    queue.mark_processing(job.id)
    queue.mark_processed(job.id)
    other_scope = authority_snapshot(
        authority_for_authenticated_scope(
            DeploymentMode.SINGLE_OWNER,
            scope=IdentityScope.from_values(project="other"),
            operations=frozenset(OperationClass),
        )
    )
    assert (
        queue.requeue_processed("session-x", ["routing"], authority_json=other_scope)
        is False
    )
    assert queue.get_by_session("session-x").status == "processed"


def test_scheduler_rejects_invalid_max_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler, "qdrant_scroll_pending", lambda: [])
    monkeypatch.setenv("CYBERBRAIN_DREAM_QUEUE_DB", str(tmp_path / "queue.sqlite"))
    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS", "0")
    with pytest.raises(ValueError, match="MAX_JOBS"):
        scheduler.run_once()


def test_scheduler_honours_env_quiet_minutes_through_settings(tmp_path, monkeypatch):
    # 90 minutes of quiet: an episode from 90 minutes ago is still too fresh
    # for a 120-minute quiet window, so env -> Settings -> cutoff must hold.
    monkeypatch.setattr(
        scheduler,
        "qdrant_scroll_pending",
        lambda: _session_points("session-quiet", hours_ago=1.5),
    )
    monkeypatch.setenv("CYBERBRAIN_DREAM_QUEUE_DB", str(tmp_path / "queue.sqlite"))
    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_QUIET_MINUTES", "120")

    summary = scheduler.run_once(dry_run=True)

    assert summary["quiet_minutes"] == 120
    assert summary["eligible_sessions"] == 0
    assert summary["deferred_active_sessions"] == 1

    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_QUIET_MINUTES", "60")
    assert scheduler.run_once(dry_run=True)["eligible_sessions"] == 1


def test_scheduler_fails_fast_on_invalid_utc_from_env(monkeypatch):
    from cyberbrain.core.errors import ConfigurationError

    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_UTC", "24:00")

    # Must fail before the wait loop instead of at the nominal run time.
    with pytest.raises(ConfigurationError, match="DREAM_SCHEDULER_UTC"):
        scheduler.run_scheduler()


def test_scheduler_reads_heartbeat_path_through_settings(tmp_path, monkeypatch):
    from cyberbrain.core.settings import Settings

    heartbeat = tmp_path / "heartbeat.json"
    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_HEARTBEAT", str(heartbeat))

    assert Settings().dream_scheduler_heartbeat == str(heartbeat)


def test_scheduler_orders_oldest_session_first(tmp_path, monkeypatch):
    points = _session_points("session-z", hours_ago=5) + _session_points(
        "session-a", hours_ago=2
    )
    monkeypatch.setattr(scheduler, "qdrant_scroll_pending", lambda: points)
    queue_path = tmp_path / "queue.sqlite"
    monkeypatch.setenv("CYBERBRAIN_DREAM_QUEUE_DB", str(queue_path))
    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS", "1")
    summary = scheduler.run_once()
    assert summary["enqueued_sessions"] == 1
    assert summary["deferred_capacity"] == 1
    # Alphabetical order would pick session-a; age order picks the older session-z.
    queue = scheduler.DreamQueue(queue_path)
    assert queue.get_by_session("session-z").status == "pending"
    with pytest.raises(KeyError):
        queue.get_by_session("session-a")
    second = scheduler.run_once()
    assert second["enqueued_sessions"] == 1
    assert queue.get_by_session("session-a").status == "pending"


def test_scheduler_cap_mixes_processed_and_new_sessions(tmp_path, monkeypatch):
    points = _session_points("old-processed", hours_ago=3)
    monkeypatch.setattr(scheduler, "qdrant_scroll_pending", lambda: points)
    queue_path = tmp_path / "queue.sqlite"
    monkeypatch.setenv("CYBERBRAIN_DREAM_QUEUE_DB", str(queue_path))
    monkeypatch.setenv("CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS", "1")
    scheduler.run_once()
    _mark_processed(scheduler.DreamQueue(queue_path), "old-processed")
    points.extend(_session_points("new-session", hours_ago=2))
    first = scheduler.run_once()
    assert first["enqueued_sessions"] == 1
    assert first["deferred_capacity"] == 1
    queue = scheduler.DreamQueue(queue_path)
    assert queue.get_by_session("old-processed").status == "pending"
    second = scheduler.run_once()
    assert second["enqueued_sessions"] == 1
    assert queue.get_by_session("new-session").status == "pending"
