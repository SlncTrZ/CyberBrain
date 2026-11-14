# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from cyberbrain.dreaming.planner import EpisodeSnippet
from cyberbrain.schemas.models import DreamStatus
from cyberbrain.storage.base import PointRepository
from cyberbrain.tenancy.enforcement import TenancyOperation
from cyberbrain.tenancy.runtime import enforce_operation, scope_conditions


class QdrantSessionEpisodeLoader:
    # Safety cap for one session's episode window. Sessions above this are
    # refused with a clear error instead of being silently truncated: a cut
    # window would dream a time-slice and mark it as the whole session.
    def __init__(
        self,
        *,
        repository: PointRepository,
        collection: str,
        limit: int = 10_000,
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self._repository = repository
        self._collection = collection
        self._limit = limit
        # State of the most recent load(): episode ids load() had to skip
        # (empty content / unparseable event_time) and ids that were still
        # pending when loaded. Cleared at the start of every load() so a
        # failed load never leaks stale ids into a later update_status().
        self.last_skipped_ids: set[str] = set()
        self.last_pending_ids: set[str] = set()
        self._last_session_id: str | None = None

    def load(self, session_id: str) -> list[EpisodeSnippet]:
        value = session_id.strip()
        if not value:
            raise ValueError("session_id must not be empty")

        self._last_session_id = value
        self.last_skipped_ids = set()
        self.last_pending_ids = set()
        plan = enforce_operation(
            TenancyOperation.BACKGROUND_EVIDENCE_READ, {"session_id": value},
        )
        # The repository scrolls in pages internally; limit is the whole
        # session window, not a page. Hitting it raises instead of silently
        # dreaming a truncated time-slice.
        points = self._repository.scroll(
            self._collection,
            qdrant_filter={
                "must": [
                    {"key": "session_id", "match": {"value": value}},
                    *scope_conditions(plan),
                ]
            },
            limit=self._limit,
        )
        if len(points) >= self._limit:
            raise ValueError(
                f"session {value!r} reached episode load limit {self._limit}; "
                "refusing to dream a truncated session"
            )
        episodes: list[EpisodeSnippet] = []
        for point in points:
            payload = point.get("payload") or {}
            evidence_id = str(point.get("id") or "").strip() or None
            if evidence_id and payload.get("dream_status") == DreamStatus.PENDING.value:
                self.last_pending_ids.add(evidence_id)
            content = str(payload.get("content") or "").strip()
            if not content:
                if evidence_id:
                    self.last_skipped_ids.add(evidence_id)
                continue
            event_time = self._event_time(payload.get("event_time"))
            if event_time is None:
                if evidence_id:
                    self.last_skipped_ids.add(evidence_id)
                continue
            project = str(payload.get("project") or "").strip() or None
            episodes.append(
                EpisodeSnippet(
                    content=content,
                    event_time=event_time,
                    project=project,
                    evidence_id=evidence_id,
                )
            )

        episodes.sort(key=lambda episode: episode.event_time)
        if not episodes:
            raise ValueError(f"session {value!r} has no usable episodic evidence")
        return episodes

    def update_status(
        self,
        session_id: str,
        *,
        status: DreamStatus,
        dream_run_id: str | None = None,
        dreamed_at: datetime | None = None,
        evidence_ids: set[str] | None = None,
    ) -> int:
        value = session_id.strip()
        if not value:
            raise ValueError("session_id must not be empty")
        enforce_operation(TenancyOperation.MEMORY_WRITE, {"session_id": value})
        plan = enforce_operation(
            TenancyOperation.BACKGROUND_EVIDENCE_READ, {"session_id": value},
        )
        points = self._repository.scroll(
            self._collection,
            qdrant_filter={
                "must": [{"key": "session_id", "match": {"value": value}}, *scope_conditions(plan)]
            },
            limit=self._limit,
        )
        raw_count = len(points)
        if evidence_ids is not None:
            wanted = {str(item) for item in evidence_ids}
            # Episodes load() had to skip are still this run's responsibility:
            # mark them with the rest instead of leaving them pending forever.
            if self._last_session_id == value:
                wanted |= self.last_skipped_ids
            points = [point for point in points if str(point.get("id")) in wanted]
            if raw_count >= self._limit and not wanted <= {
                str(point.get("id")) for point in points
            }:
                raise ValueError(
                    f"session {value!r} reached episode status update limit {self._limit}; "
                    "some requested evidence may lie beyond the fetched window"
                )
        elif raw_count >= self._limit:
            raise ValueError(
                f"session {value!r} reached episode status update limit {self._limit}"
            )
        if status is DreamStatus.FAILED:
            # A failed run must not flip episodes an earlier run already
            # processed: only currently-pending evidence may become failed.
            points = [
                point
                for point in points
                if (point.get("payload") or {}).get("dream_status")
                == DreamStatus.PENDING.value
            ]
        payload = {"dream_status": status.value}
        if dream_run_id is not None:
            payload["dream_run_id"] = dream_run_id
        if dreamed_at is not None:
            if dreamed_at.tzinfo is None or dreamed_at.utcoffset() is None:
                raise ValueError("dreamed_at must include a timezone")
            payload["dreamed_at"] = dreamed_at.astimezone(UTC).isoformat()
        for point in points:
            self._repository.set_payload(
                self._collection,
                point_id=UUID(str(point["id"])),
                payload=payload,
            )
        return len(points)

    @staticmethod
    def _event_time(value: object) -> datetime | None:
        if isinstance(value, datetime):
            return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
        if isinstance(value, int | float):
            seconds = float(value) / 1000 if value > 10_000_000_000 else float(value)
            try:
                return datetime.fromtimestamp(seconds, tz=UTC)
            except (OSError, OverflowError, ValueError):
                return None
        return None
