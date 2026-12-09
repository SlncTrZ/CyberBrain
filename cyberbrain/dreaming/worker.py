# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Protocol

from cyberbrain.core.metrics import MetricsRegistry
from cyberbrain.dreaming.engine import DreamingEngine
from cyberbrain.dreaming.planner import EpisodeSnippet
from cyberbrain.dreaming.promotion import DreamPromotionCoordinator
from cyberbrain.dreaming.queue import (
    DREAM_STAGE_EVALUATED,
    DREAM_STAGE_PLANNED,
    DreamJob,
    DreamQueue,
)
from cyberbrain.dreaming.reasoner import DreamReasoningRequest
from cyberbrain.dreaming.request_codec import (
    dream_run_id_for_request,
    evidence_digest,
    parse_request,
    request_snapshot_json,
)
from cyberbrain.dreaming.writeback import DreamWritebackCoordinator, DreamWriteResult
from cyberbrain.schemas.models import DreamStatus
from cyberbrain.tenancy.auth import DeploymentMode, current_authority
from cyberbrain.tenancy.durable import bind_job_authority, restore_authority
from cyberbrain.tenancy.limiter import QuotaExceededError, SQLiteQuotaLimiter
from cyberbrain.tenancy.quota import QuotaResource


class SessionEpisodeLoader(Protocol):
    # Episode ids that were still pending when load() last ran. The worker's
    # failure path may only fail these: episodes an earlier run already
    # processed must keep their status.
    last_pending_ids: set[str]

    def load(self, session_id: str) -> list[EpisodeSnippet]: ...

    def update_status(
        self,
        session_id: str,
        *,
        status: DreamStatus,
        dream_run_id: str | None = None,
        dreamed_at: datetime | None = None,
        evidence_ids: set[str] | None = None,
    ) -> int: ...


@dataclass(frozen=True)
class DreamWorkerResult:
    job_id: int
    session_id: str
    status: str
    dream_run_id: str | None
    writes: list[DreamWriteResult]
    error: str | None = None


class DreamWorker:
    def __init__(
        self,
        *,
        queue: DreamQueue,
        session_loader: SessionEpisodeLoader,
        engine: DreamingEngine,
        promotion: DreamPromotionCoordinator,
        writeback: DreamWritebackCoordinator,
        metrics: MetricsRegistry | None = None,
        quota_limiter: SQLiteQuotaLimiter | None = None,
        deployment_mode: DeploymentMode = DeploymentMode.SINGLE_OWNER,
    ) -> None:
        self._queue = queue
        self._session_loader = session_loader
        self._engine = engine
        self._promotion = promotion
        self._writeback = writeback
        self._metrics = metrics
        self._quota_limiter = quota_limiter
        self._deployment_mode = deployment_mode

    def process_next(self) -> DreamWorkerResult | None:
        job = self._queue.claim_next(deployment_mode=self._deployment_mode)
        if job is None:
            return None
        return self.process_job(job)

    def process_job(self, job: DreamJob) -> DreamWorkerResult:
        if self._deployment_mode is not DeploymentMode.SINGLE_OWNER:
            if job.authority_json is None or (
                restore_authority(job.authority_json).deployment_mode is not self._deployment_mode
            ):
                raise ValueError("legacy or incompatible job requires an explicit migration")
        with bind_job_authority(job.authority_json):
            return self._process_scoped_job(job)

    def _process_scoped_job(self, job: DreamJob) -> DreamWorkerResult:
        if job.status != "processing":
            raise ValueError("Dream job must be claimed before processing")
        started = monotonic()
        if self._metrics is not None:
            self._metrics.increment("dream_jobs_started_total")
        dream_run_id: str | None = None
        evidence_ids: set[str] = set()
        snapshot_evidence_ids: set[str] = set()
        try:
            if self._quota_limiter is not None:
                self._quota_limiter.reserve(
                    current_authority(), {QuotaResource.BACKGROUND_REASONING: 1},
                )
            stage = self._queue.get_stage(job.id)
            episodes = self._session_loader.load(job.session_id)
            evidence_ids = {episode.evidence_id for episode in episodes if episode.evidence_id}
            if stage is None:
                request = self._planned_request(job, episodes)
            else:
                # Resume the exact snapshot: the reason-task inbox caches
                # results by task_id, and task IDs derive from request_id, so a
                # rebuilt request would orphan completed work and re-spend it.
                request = parse_request(stage.request_json)
                if request.session_id != job.session_id:
                    raise ValueError(
                        "dream stage snapshot belongs to a different session; "
                        "explicit repair required"
                    )
                if self._metrics is not None:
                    self._metrics.increment("dream_jobs_resumed_total")
            snapshot_evidence_ids = {
                item.id for items in request.evidence_by_topic.values() for item in items
            }
            dry_run = self._engine.reason_prepared(request)
            evaluation = self._promotion.evaluate(
                request=dry_run.request,
                result=dry_run.result,
                dream_run_id=dream_run_id_for_request(request.request_id),
            )
            dream_run_id = evaluation.dream_run.id
            self._queue.save_stage(
                job.id,
                stage=DREAM_STAGE_EVALUATED,
                request_id=request.request_id,
                request_json=request_snapshot_json(request),
                evidence_digest=evidence_digest(request),
                dream_run_id=dream_run_id,
            )
            writes = self._writeback.write_and_audit(
                request=dry_run.request,
                result=dry_run.result,
                gate=evaluation.gate,
                dream_run_id=dream_run_id,
            )
            # Only evidence this run actually reasoned over is marked processed:
            # Episodes stored after the snapshot was taken stay pending for the
            # next run instead of being recorded as dreamed.
            self._session_loader.update_status(
                job.session_id,
                status=DreamStatus.PROCESSED,
                dream_run_id=dream_run_id,
                dreamed_at=datetime.now(UTC),
                evidence_ids=snapshot_evidence_ids,
            )
            self._queue.mark_processed(job.id)
            self._queue.clear_stage(job.id)
            if self._metrics is not None:
                self._metrics.increment("dream_jobs_processed_total")
                self._metrics.increment("dream_write_results_total", len(writes))
                self._metrics.observe("dream_job_seconds", monotonic() - started)
            return DreamWorkerResult(
                job_id=job.id,
                session_id=job.session_id,
                status="processed",
                dream_run_id=dream_run_id,
                writes=writes,
            )
        except QuotaExceededError as exc:
            self._queue.defer(job.id, retry_after=exc.retry_after)
            if self._metrics is not None:
                self._metrics.increment("dream_quota_deferred_total")
            return DreamWorkerResult(
                job_id=job.id, session_id=job.session_id, status="deferred",
                dream_run_id=None, writes=[], error="quota_exceeded",
            )
        except Exception as exc:
            try:
                # Only evidence that was still pending when this run loaded
                # the session may become failed. Episodes an earlier run
                # already processed keep their status; update_status enforces
                # the same rule at the storage boundary. Loaders without
                # last_pending_ids fall back to this run's loaded evidence.
                pending_ids = getattr(self._session_loader, "last_pending_ids", None)
                failed_ids = (
                    set(pending_ids) if pending_ids is not None else set(evidence_ids)
                )
                if snapshot_evidence_ids:
                    # A resumed run can see Episodes stored after its snapshot;
                    # those were never reasoned over, so a failed attempt must
                    # not mark them failed either.
                    failed_ids &= snapshot_evidence_ids
                self._session_loader.update_status(
                    job.session_id,
                    status=DreamStatus.FAILED,
                    dream_run_id=dream_run_id,
                    evidence_ids=failed_ids,
                )
            except Exception:
                pass
            self._queue.mark_failed(job.id, str(exc))
            if self._metrics is not None:
                self._metrics.increment("dream_jobs_failed_total")
                self._metrics.observe("dream_job_seconds", monotonic() - started)
            return DreamWorkerResult(
                job_id=job.id,
                session_id=job.session_id,
                status="failed",
                dream_run_id=dream_run_id,
                writes=[],
                error=str(exc),
            )

    def _planned_request(
        self, job: DreamJob, episodes: list[EpisodeSnippet],
    ) -> DreamReasoningRequest:
        """Build the run request once and checkpoint it before reasoning."""
        request = self._engine.prepare_request(
            episodes,
            session_id=job.session_id,
            focal_topics=job.topics or None,
        )
        self._queue.save_stage(
            job.id,
            stage=DREAM_STAGE_PLANNED,
            request_id=request.request_id,
            request_json=request_snapshot_json(request),
            evidence_digest=evidence_digest(request),
        )
        return request
