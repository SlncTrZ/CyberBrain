# SPDX-License-Identifier: MPL-2.0
"""Nightly deterministic Dream enqueue scheduler."""

from __future__ import annotations

import argparse
import json
import time
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from cyberbrain.core.settings import Settings
from cyberbrain.dreaming.heartbeat import heartbeat_status, write_heartbeat
from cyberbrain.dreaming.queue import PROCESSED_STATUS, DreamQueue
from cyberbrain.tenancy import (
    IdentityScope,
    OperationClass,
    authority_for_authenticated_scope,
)
from cyberbrain.tenancy.durable import authority_snapshot, identity_key


@dataclass
class SessionCandidate:
    session_id: str
    latest_event: datetime
    episode_count: int = 0
    topics: Counter[str] = field(default_factory=Counter)
    projects: Counter[str] = field(default_factory=Counter)
    authority_json: str | None = None


def parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    if isinstance(value, int | float):
        numeric = float(value)
        seconds = numeric / 1000 if numeric > 10_000_000_000 else numeric
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    return None


def qdrant_scroll_pending() -> list[dict[str, Any]]:
    # Deployment configuration comes from Settings (SOC): the scheduler never
    # reads these knobs from os.environ directly, so a bad value is a typed,
    # validated configuration error instead of an untyped string parse.
    settings = Settings()
    base_url = settings.qdrant_url.rstrip("/")
    collection = settings.episodic_collection
    api_key = (settings.qdrant_api_key or "").strip()
    page_size = settings.dream_scheduler_page_size
    max_points = settings.dream_scheduler_max_points

    # Defence in depth: Settings validates the same bounds, but this function
    # is also reachable on its own, so keep the cheap guards.
    if page_size < 1:
        raise ValueError("CYBERBRAIN_DREAM_SCHEDULER_PAGE_SIZE must be >= 1")
    if max_points < 1:
        raise ValueError("CYBERBRAIN_DREAM_SCHEDULER_MAX_POINTS must be >= 1")

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["api-key"] = api_key

    points: list[dict[str, Any]] = []
    offset: object | None = None
    while len(points) < max_points:
        body: dict[str, Any] = {
            "limit": min(page_size, max_points - len(points)),
            "with_payload": True,
            "with_vector": False,
            "filter": {
                "must": [
                    {"key": "dream_status", "match": {"value": "pending"}},
                ]
            },
        }
        if offset is not None:
            body["offset"] = offset

        request = urllib.request.Request(
            f"{base_url}/collections/{collection}/points/scroll",
            data=json.dumps(body).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
        result = payload.get("result") or {}
        batch = result.get("points") or []
        points.extend(batch)
        offset = result.get("next_page_offset")
        if not batch or offset is None:
            break

    if len(points) >= max_points:
        raise RuntimeError(
            f"pending Episode scan reached safety cap {max_points}; refusing partial enqueue"
        )
    return points


def collect_candidates(points: list[dict[str, Any]]) -> dict[str, SessionCandidate]:
    sessions: dict[str, SessionCandidate] = {}
    partitions: dict[tuple[str, str], str] = {}
    # One deployment-mode read per run, through the same Settings the server
    # uses, instead of a per-point os.environ lookup.
    mode = Settings().deployment_mode
    for point in points:
        payload = point.get("payload") or {}
        session_id = str(payload.get("session_id") or "").strip()
        event_time = parse_time(payload.get("event_time"))
        if not session_id or event_time is None:
            continue

        identity = {
            key: payload[key] for key in ("tenant", "user", "agent", "project")
            if payload.get(key) is not None
        }
        try:
            scoped_authority = authority_for_authenticated_scope(
                mode, scope=IdentityScope.from_values(**identity),
                operations=frozenset(OperationClass),
            )
        except ValueError:
            # An unknown identity skips only this session's points; it must
            # never abort the whole night's scheduling run.
            print(json.dumps({
                "event": "dream_scheduler_skipped_identity",
                "session_id": session_id,
                "mode": mode.value,
            }, ensure_ascii=False), flush=True)
            continue
        snapshot = authority_snapshot(scoped_authority)
        partition = (session_id, identity_key(snapshot))
        group_key = partitions.get(partition)
        if group_key is None:
            group_key = (
                session_id if session_id not in sessions
                else session_id + ":" + str(len(sessions))
            )
            partitions[partition] = group_key
        candidate = sessions.get(group_key)
        if candidate is None:
            candidate = SessionCandidate(
                session_id=session_id, latest_event=event_time, authority_json=snapshot,
            )
            sessions[group_key] = candidate
        candidate.episode_count += 1
        if event_time > candidate.latest_event:
            candidate.latest_event = event_time

        topic = str(payload.get("topic") or "").strip()
        if topic:
            candidate.topics[topic] += 1
        project = str(payload.get("project") or "").strip()
        if project:
            candidate.projects[project] += 1
    return sessions


def top_values(counter: Counter[str], limit: int) -> list[str]:
    if limit < 0:
        raise ValueError("limit must be >= 0")
    return [
        value
        for value, _count in sorted(
            counter.items(),
            key=lambda item: (-item[1], item[0].casefold()),
        )[:limit]
    ]


def run_once(*, dry_run: bool = False) -> dict[str, Any]:
    now = datetime.now(UTC)
    settings = Settings()
    quiet_minutes = settings.dream_scheduler_quiet_minutes
    topic_limit = settings.dream_scheduler_topic_limit
    enqueue_limit = settings.dream_scheduler_max_jobs
    # Defence in depth with the historical operator-facing messages; the
    # authoritative type/bounds check lives in Settings.
    if enqueue_limit < 1:
        raise ValueError("CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS must be >= 1")
    if quiet_minutes < 0:
        raise ValueError("CYBERBRAIN_DREAM_SCHEDULER_QUIET_MINUTES must be >= 0")
    if topic_limit < 0:
        raise ValueError("CYBERBRAIN_DREAM_SCHEDULER_TOPIC_LIMIT must be >= 0")
    settings.validate_dream_scheduler()

    cutoff = now - timedelta(minutes=quiet_minutes)
    queue = DreamQueue(settings.dream_queue_db)

    try:
        points = qdrant_scroll_pending()
    except RuntimeError as exc:
        # The pending scan hit its safety cap: refuse a partial enqueue, but
        # do not go silent -- emit the summary so the night is observable,
        # then let the error propagate so run_scheduler records the failure
        # in the heartbeat.
        cap = settings.dream_scheduler_max_points
        print(json.dumps({
            "event": "dream_scheduler_summary",
            "run_at": now.isoformat(),
            "pending_points": cap,
            "pending_sessions": 0,
            "eligible_sessions": 0,
            "enqueued_sessions": 0,
            "deferred_active_sessions": 0,
            "skipped_existing_jobs": 0,
            "selected_sessions": 0,
            "deferred_capacity": 0,
            "quiet_minutes": quiet_minutes,
            "dry_run": dry_run,
            "error": "pending_scan_cap_reached",
            "error_detail": str(exc),
        }, ensure_ascii=False), flush=True)
        raise
    sessions = collect_candidates(points)
    eligible = 0
    enqueued = 0
    deferred_active = 0
    skipped_existing = 0
    selected = 0
    deferred_capacity = 0

    # Oldest first: a session that has waited longest gets the scarce slots.
    # Tie-break on the group key so the order stays deterministic.
    for group_key in sorted(
        sessions, key=lambda key: (sessions[key].latest_event, key)
    ):
        candidate = sessions[group_key]
        session_id = candidate.session_id
        if candidate.latest_event > cutoff:
            deferred_active += 1
            continue

        try:
            existing = queue.get_by_session(session_id, authority_json=candidate.authority_json)
        except KeyError:
            existing = None
        except Exception as exc:
            print(json.dumps({
                "event": "dream_scheduler_lookup_failed",
                "session_id": session_id,
                "error": type(exc).__name__,
            }, ensure_ascii=False), flush=True)
            continue
        if existing is not None and existing.status != PROCESSED_STATUS:
            # pending/processing/failed jobs and the requeue-exhausted
            # terminal status are never revivable here, so they must not take
            # one of the scarce nightly slots.
            skipped_existing += 1
            continue

        eligible += 1
        if selected >= enqueue_limit:
            deferred_capacity += 1
            continue
        topics = top_values(candidate.topics, topic_limit)
        projects = top_values(candidate.projects, 3)
        event = {
            "event": "dream_scheduler_candidate",
            "session_id": session_id,
            "episodes": candidate.episode_count,
            "latest_event": candidate.latest_event.isoformat(),
            "projects": projects,
            "topics": topics,
            "dry_run": dry_run,
        }
        print(json.dumps(event, ensure_ascii=False), flush=True)
        if dry_run:
            selected += 1
            continue
        try:
            if existing is None:
                queue.enqueue(session_id, topics, authority_json=candidate.authority_json)
            elif candidate.authority_json is not None:
                if not queue.requeue_processed(
                    session_id, topics, authority_json=candidate.authority_json,
                ):
                    # Refused (requeue cap, scope mismatch or a lost race):
                    # do not consume a slot that another session can use.
                    continue
            else:
                # No scoped authority to requeue with; leave the slot free.
                continue
        except Exception as exc:
            # One bad session must not abort the night: log and move on.
            print(json.dumps({
                "event": "dream_scheduler_enqueue_failed",
                "session_id": session_id,
                "error": type(exc).__name__,
            }, ensure_ascii=False), flush=True)
            continue
        selected += 1
        enqueued += 1

    summary = {
        "event": "dream_scheduler_summary",
        "run_at": now.isoformat(),
        "pending_points": len(points),
        "pending_sessions": len(sessions),
        "eligible_sessions": eligible,
        "enqueued_sessions": enqueued,
        "deferred_active_sessions": deferred_active,
        "skipped_existing_jobs": skipped_existing,
        "selected_sessions": selected,
        "deferred_capacity": deferred_capacity,
        "quiet_minutes": quiet_minutes,
        "dry_run": dry_run,
    }
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return summary


def next_run(now: datetime, hour: int, minute: int) -> datetime:
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("scheduler UTC time is out of range")
    current = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return target


def parse_schedule(value: str) -> tuple[int, int]:
    schedule = value.strip()
    try:
        hour_text, minute_text = schedule.split(":", 1)
        hour = int(hour_text)
        minute = int(minute_text)
    except (ValueError, TypeError) as exc:
        raise ValueError("CYBERBRAIN_DREAM_SCHEDULER_UTC must be HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("scheduler UTC time is out of range")
    return hour, minute


def run_scheduler() -> None:
    settings = Settings()
    settings.validate_dream_scheduler()
    schedule = settings.dream_scheduler_utc.strip()
    hour, minute = parse_schedule(schedule)

    heartbeat_path = settings.dream_scheduler_heartbeat
    last_success = None
    last_error = None
    while True:
        now = datetime.now(UTC)
        target = next_run(now, hour, minute)
        print(
            json.dumps(
                {
                    "event": "dream_scheduler_wait",
                    "schedule_utc": schedule,
                    "next_run": target.isoformat(),
                }
            ),
            flush=True,
        )
        while True:
            if heartbeat_path:
                write_heartbeat(
                    heartbeat_path, phase="waiting", next_run=target,
                    last_success=last_success, error=last_error,
                )
            remaining = (target - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                break
            time.sleep(min(remaining, 60.0))
        try:
            if heartbeat_path:
                write_heartbeat(
                    heartbeat_path, phase="running", next_run=target,
                    last_success=last_success,
                )
            run_once(dry_run=False)
            last_success = datetime.now(UTC)
            last_error = None
        except Exception as exc:
            last_error = type(exc).__name__
            if heartbeat_path:
                write_heartbeat(
                    heartbeat_path, phase="error", next_run=target,
                    last_success=last_success, error=last_error,
                )
            print(
                json.dumps(
                    {
                        "event": "dream_scheduler_error",
                        "type": type(exc).__name__,
                    }
                ),
                flush=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check-heartbeat", metavar="PATH")
    args = parser.parse_args()
    if args.check_heartbeat:
        status = heartbeat_status(args.check_heartbeat)
        print(json.dumps(status))
        raise SystemExit(0 if status["healthy"] else 1)
    if args.once:
        run_once(dry_run=args.dry_run)
    else:
        run_scheduler()


if __name__ == "__main__":
    main()
