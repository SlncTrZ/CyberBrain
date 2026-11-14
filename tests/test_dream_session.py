# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from cyberbrain.dreaming.session import QdrantSessionEpisodeLoader
from cyberbrain.schemas.models import DreamStatus


class FakeRepository:
    """Minimal PointRepository: scroll filters on session_id, honors limit."""

    def __init__(self, points: list[dict]) -> None:
        self.points: dict[str, dict] = {point["id"]: point for point in points}
        self.set_calls: list[tuple[str, dict]] = []

    def scroll(self, collection: str, *, qdrant_filter=None, limit: int = 100) -> list[dict]:
        session_id = None
        for condition in (qdrant_filter or {}).get("must", []):
            if condition.get("key") == "session_id":
                session_id = condition.get("match", {}).get("value")
        matched = [
            point
            for point in self.points.values()
            if session_id is None or point["payload"].get("session_id") == session_id
        ]
        return matched[:limit]

    def set_payload(self, collection: str, *, point_id, payload: dict) -> None:
        self.points[str(point_id)]["payload"].update(payload)
        self.set_calls.append((str(point_id), dict(payload)))


def _point(
    *,
    session_id: str,
    content: str = "episode",
    event_time: datetime | None = None,
    dream_status: str = "pending",
) -> dict:
    when = event_time or datetime(2026, 9, 4, 1, 0, tzinfo=UTC)
    return {
        "id": str(uuid4()),
        "payload": {
            "session_id": session_id,
            "content": content,
            "event_time": when.isoformat(),
            "dream_status": dream_status,
        },
    }


def _loader(repo: FakeRepository, *, limit: int = 10_000) -> QdrantSessionEpisodeLoader:
    return QdrantSessionEpisodeLoader(
        repository=repo, collection="cyberbrain_episodic", limit=limit
    )


def test_loader_loads_large_session_beyond_old_limit() -> None:
    base = datetime(2026, 9, 4, 1, 0, tzinfo=UTC)
    # 1,200 points inserted newest-first: load() must return all of them,
    # sorted oldest-first, instead of cutting at the old 1,000 cap.
    points = [
        _point(
            session_id="big",
            content=f"episode {index}",
            event_time=base + timedelta(minutes=index),
        )
        for index in reversed(range(1200))
    ]
    loader = _loader(FakeRepository(points))

    episodes = loader.load("big")

    assert len(episodes) == 1200
    assert [episode.event_time for episode in episodes] == sorted(
        episode.event_time for episode in episodes
    )
    assert episodes[0].content == "episode 0"
    assert episodes[-1].content == "episode 1199"


def test_loader_refuses_session_at_new_cap() -> None:
    points = [_point(session_id="capped") for _ in range(6)]
    repo = FakeRepository(points)
    loader = _loader(repo, limit=5)

    with pytest.raises(ValueError, match="load limit"):
        loader.load("capped")
    with pytest.raises(ValueError, match="status update limit"):
        loader.update_status("capped", status=DreamStatus.PROCESSED)
    # Filter-before-cap: wanted ids that are all inside the fetched window
    # do not raise, even though the raw session is over the cap.
    wanted = {points[0]["id"], points[1]["id"]}
    assert loader.update_status(
        "capped", status=DreamStatus.PROCESSED, evidence_ids=wanted
    ) == 2
    assert repo.points[points[0]["id"]]["payload"]["dream_status"] == "processed"
    # A wanted id outside the fetched window still raises.
    with pytest.raises(ValueError, match="status update limit"):
        loader.update_status(
            "capped", status=DreamStatus.PROCESSED, evidence_ids={"missing-id"}
        )


def test_loader_marks_skipped_episodes_processed() -> None:
    good = [_point(session_id="mixed") for _ in range(2)]
    empty = _point(session_id="mixed", content="   ")
    bad_time = _point(session_id="mixed")
    bad_time["payload"]["event_time"] = "not-a-time"
    done = _point(session_id="mixed", dream_status="processed")
    repo = FakeRepository(good + [empty, bad_time, done])
    loader = _loader(repo)

    episodes = loader.load("mixed")

    assert len(episodes) == 3
    assert loader.last_skipped_ids == {empty["id"], bad_time["id"]}
    marked = loader.update_status(
        "mixed",
        status=DreamStatus.PROCESSED,
        evidence_ids={episode.evidence_id for episode in episodes},
    )
    assert marked == 5
    assert repo.points[empty["id"]]["payload"]["dream_status"] == "processed"
    assert repo.points[bad_time["id"]]["payload"]["dream_status"] == "processed"


def test_loader_failed_marks_only_pending_episodes() -> None:
    done = _point(session_id="mixed", dream_status="processed")
    pending = [_point(session_id="mixed") for _ in range(2)]
    repo = FakeRepository([done, *pending])
    loader = _loader(repo)

    episodes = loader.load("mixed")
    marked = loader.update_status(
        "mixed",
        status=DreamStatus.FAILED,
        evidence_ids={episode.evidence_id for episode in episodes},
    )

    assert marked == 2
    assert repo.points[done["id"]]["payload"]["dream_status"] == "processed"
    for point in pending:
        assert repo.points[point["id"]]["payload"]["dream_status"] == "failed"


def test_loader_does_not_mark_episodes_arriving_after_load() -> None:
    first = _point(session_id="late")
    repo = FakeRepository([first])
    loader = _loader(repo)

    episodes = loader.load("late")
    assert len(episodes) == 1
    late = _point(session_id="late")
    repo.points[late["id"]] = late
    marked = loader.update_status(
        "late",
        status=DreamStatus.PROCESSED,
        evidence_ids={episodes[0].evidence_id},
    )

    assert marked == 1
    assert repo.points[first["id"]]["payload"]["dream_status"] == "processed"
    assert repo.points[late["id"]]["payload"]["dream_status"] == "pending"
