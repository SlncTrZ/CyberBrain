# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cyberbrain.tenancy.auth import (
    DeploymentMode,
    authority_for_authenticated_scope,
    current_authority,
)
from cyberbrain.tenancy.durable import (
    authority_snapshot,
    identity_key,
    restore_authority,
    snapshot_sql_filter,
    snapshot_visible,
)
from cyberbrain.tenancy.enforcement import TenancyOperation
from cyberbrain.tenancy.models import OperationClass
from cyberbrain.tenancy.runtime import enforce_operation

# Job status vocabulary. `processed` is the normal completion state and the
# only state the nightly scheduler may revive with new evidence.
PROCESSED_STATUS = "processed"
# Terminal, inspectable state for a processed job that used up its requeue
# budget. It leaves the eligible set (so it stops consuming scarce nightly
# slots) but keeps its topics, attempt history and last_error, and an explicit
# operator `dream_enqueue` can still revive it.
REQUEUE_EXHAUSTED_STATUS = "requeue_exhausted"
MANUAL_REVIVABLE_STATUSES = (PROCESSED_STATUS, REQUEUE_EXHAUSTED_STATUS)
_REVIVABLE_SQL = ", ".join(f"'{value}'" for value in MANUAL_REVIVABLE_STATUSES)

# An explicit operator enqueue revives a processed/exhausted job in place:
# scheduling state is reset so the session can be dreamed again, while the
# requeue counter (audit trail of automatic re-dreams) is preserved.
_ENQUEUE_SQL = f"""
    INSERT INTO dream_jobs (
        session_id, topics_json, status, attempt_count, created_at, updated_at,
        authority_json, scope_key
    ) VALUES (?, ?, 'pending', 0, ?, ?, ?, ?)
    ON CONFLICT(session_id, scope_key) DO UPDATE SET
        topics_json=excluded.topics_json,
        updated_at=excluded.updated_at,
        status=CASE WHEN dream_jobs.status IN ({_REVIVABLE_SQL})
            THEN 'pending' ELSE dream_jobs.status END,
        attempt_count=CASE WHEN dream_jobs.status IN ({_REVIVABLE_SQL})
            THEN 0 ELSE dream_jobs.attempt_count END,
        available_at=CASE WHEN dream_jobs.status IN ({_REVIVABLE_SQL})
            THEN 0 ELSE dream_jobs.available_at END,
        last_error=CASE WHEN dream_jobs.status IN ({_REVIVABLE_SQL})
            THEN NULL ELSE dream_jobs.last_error END
"""


@dataclass(frozen=True)
class DreamJob:
    id: int
    session_id: str
    topics: list[str]
    status: str
    attempt_count: int
    created_at: str
    updated_at: str
    last_error: str | None
    authority_json: str | None = None
    requeue_count: int = 0


# Durable per-stage checkpoint for a claimed job. A worker crash leaves the job
# row behind; without the checkpoint the retry would rebuild the reasoning
# request from live retrieval, mint a new request_id, and orphan every task the
# reason-task inbox had already completed. The stage row keeps the *snapshot*
# and the run identity, so a retry continues instead of restarting.
DREAM_STAGE_PLANNED = "planned"
DREAM_STAGE_EVALUATED = "evaluated"
DREAM_STAGE_VALUES = (DREAM_STAGE_PLANNED, DREAM_STAGE_EVALUATED)


@dataclass(frozen=True)
class DreamJobStage:
    job_id: int
    stage: str
    request_id: str
    dream_run_id: str | None
    request_json: str
    evidence_digest: str
    updated_at: str


class DreamQueue:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS dream_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL UNIQUE,
                    topics_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_error TEXT
                )
                """
            )

            connection.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(dream_jobs)")}
            if "authority_json" not in columns:
                connection.execute("ALTER TABLE dream_jobs RENAME TO dream_jobs_legacy")
                connection.execute("""
                    CREATE TABLE dream_jobs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL, topics_json TEXT NOT NULL,
                        status TEXT NOT NULL, attempt_count INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_error TEXT,
                        authority_json TEXT, scope_key TEXT NOT NULL DEFAULT '{}',
                        UNIQUE(session_id, scope_key)
                    )
                """)
                connection.execute("""
                    INSERT INTO dream_jobs (
                        id, session_id, topics_json, status, attempt_count,
                        created_at, updated_at, last_error
                    ) SELECT id, session_id, topics_json, status, attempt_count,
                             created_at, updated_at, last_error FROM dream_jobs_legacy
                """)
                connection.execute("DROP TABLE dream_jobs_legacy")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(dream_jobs)")}
            if "available_at" not in columns:
                connection.execute(
                    "ALTER TABLE dream_jobs ADD COLUMN available_at REAL NOT NULL DEFAULT 0"
                )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(dream_jobs)")}
            if "requeue_count" not in columns:
                connection.execute(
                    "ALTER TABLE dream_jobs ADD COLUMN requeue_count INTEGER NOT NULL DEFAULT 0"
                )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS dream_job_stages (
                    job_id INTEGER PRIMARY KEY,
                    stage TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    dream_run_id TEXT,
                    request_json TEXT NOT NULL,
                    evidence_digest TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def enqueue(
        self, session_id: str, topics: list[str], *, authority_json: str | None = None,
    ) -> DreamJob:
        plan = enforce_operation(TenancyOperation.MEMORY_WRITE, {"session_id": session_id})
        caller = current_authority()
        if authority_json is None and caller is not None:
            # The server owns consolidation after an authorized write/enqueue.
            # Delegate internal operations inside the same concrete scope only.
            delegated = authority_for_authenticated_scope(
                caller.deployment_mode, scope=plan.effective_scope,
                operations=frozenset(OperationClass),
            )
            snapshot = authority_snapshot(delegated)
        else:
            snapshot = authority_json or authority_snapshot()
        restore_authority(snapshot)
        key = identity_key(snapshot)
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute(
                _ENQUEUE_SQL,
                (session_id, json.dumps(topics, ensure_ascii=False), now, now, snapshot, key),
            )
        return self.get_by_session(session_id, authority_json=snapshot)

    # A processed job may be dreamed again at most three times. Every requeue
    # re-dreams the whole session, so an unbounded cycle would burn reasoner
    # budget on a session whose pending points can never be marked processed.
    MAX_REQUEUE_COUNT = 3

    def requeue_processed(
        self, session_id: str, topics: list[str], *, authority_json: str,
    ) -> bool:
        """Atomically schedule new pending evidence for a completed scoped job.

        Returns False (never raises) when the job is missing, out of scope,
        not processed, or already requeued MAX_REQUEUE_COUNT times. Reaching
        the cap also moves the job to REQUEUE_EXHAUSTED_STATUS so it stops
        competing for nightly scheduler slots while staying inspectable; an
        explicit operator enqueue can still revive it.
        """
        restore_authority(authority_json)
        enforce_operation(TenancyOperation.MEMORY_WRITE, {"session_id": session_id})
        try:
            job = self.get_by_session(session_id, authority_json=authority_json)
        except KeyError:
            print(json.dumps({
                "event": "dream_requeue_refused",
                "session_id": session_id,
                "reason": "scope_mismatch_or_missing",
            }, ensure_ascii=False), flush=True)
            return False
        if job.status != PROCESSED_STATUS:
            print(json.dumps({
                "event": "dream_requeue_refused",
                "session_id": session_id,
                "reason": "not_processed",
                "status": job.status,
            }, ensure_ascii=False), flush=True)
            return False
        if job.requeue_count >= self.MAX_REQUEUE_COUNT:
            self._exhaust_requeue(session_id, authority_json=authority_json)
            print(json.dumps({
                "event": "dream_requeue_refused",
                "session_id": session_id,
                "reason": "requeue_cap_reached",
                "requeue_count": job.requeue_count,
                "terminal_status": REQUEUE_EXHAUSTED_STATUS,
            }, ensure_ascii=False), flush=True)
            return False
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            result = connection.execute(
                """
                UPDATE dream_jobs SET status='pending', topics_json=?, attempt_count=0,
                    updated_at=?, last_error=NULL, available_at=0,
                    requeue_count=requeue_count+1
                WHERE session_id=? AND scope_key=? AND status='processed'
                    AND requeue_count < ?
                """,
                (json.dumps(topics, ensure_ascii=False), now,
                 session_id, identity_key(authority_json), self.MAX_REQUEUE_COUNT),
            )
        if result.rowcount != 1:
            print(json.dumps({
                "event": "dream_requeue_refused",
                "session_id": session_id,
                "reason": "requeue_raced_or_capped",
            }, ensure_ascii=False), flush=True)
            return False
        return True

    def _exhaust_requeue(self, session_id: str, *, authority_json: str) -> bool:
        """Move a capped processed job to its terminal status atomically.

        Single conditional UPDATE: a concurrent requeue either wins the
        processed->pending transition or this one wins processed->exhausted;
        both cannot apply, so the cap invariant holds without a lock.
        """
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            result = connection.execute(
                """
                UPDATE dream_jobs
                SET status=?, last_error=?, updated_at=?
                WHERE session_id=? AND scope_key=? AND status='processed'
                    AND requeue_count >= ?
                """,
                (
                    REQUEUE_EXHAUSTED_STATUS,
                    "requeue_cap_reached: "
                    f"{self.MAX_REQUEUE_COUNT} automatic requeues already used",
                    now,
                    session_id,
                    identity_key(authority_json),
                    self.MAX_REQUEUE_COUNT,
                ),
            )
        return result.rowcount == 1

    def get_by_session(
        self, session_id: str, *, authority_json: str | None = None,
    ) -> DreamJob:
        snapshot = authority_json
        with self._connect() as connection:
            if snapshot is None:
                clause, parameters = snapshot_sql_filter("authority_json")
                rows = connection.execute(
                    "SELECT * FROM dream_jobs WHERE session_id = ?" + clause,
                    (session_id, *parameters),
                ).fetchall()
                if len(rows) != 1:
                    raise KeyError(session_id)
                row = rows[0]
            else:
                row = connection.execute(
                    "SELECT * FROM dream_jobs WHERE session_id = ? AND scope_key = ?",
                    (session_id, identity_key(snapshot)),
                ).fetchone()
        if row is None or not snapshot_visible(row["authority_json"]):
            raise KeyError(session_id)
        return self._row_to_job(row)

    def pending(self, *, limit: int = 20) -> list[DreamJob]:
        scope_clause, parameters = snapshot_sql_filter("authority_json")
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM dream_jobs
                WHERE status = 'pending' AND available_at <= ?
                """ + scope_clause + """
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (time.time(), *parameters, limit),
            ).fetchall()
        return [self._row_to_job(row) for row in rows]

    def claim_next(
        self, *, deployment_mode: DeploymentMode = DeploymentMode.SINGLE_OWNER,
    ) -> DreamJob | None:
        scope_clause, parameters = snapshot_sql_filter("authority_json")
        if deployment_mode is not DeploymentMode.SINGLE_OWNER:
            scope_clause += " AND json_extract(authority_json, '$.mode') = ?"
            parameters.append(deployment_mode.value)
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT id FROM dream_jobs
                WHERE status='pending' AND available_at <= ?
                """ + scope_clause + """
                ORDER BY created_at ASC
                LIMIT 1
                """, (time.time(), *parameters),
            ).fetchone()
            if row is None:
                return None
            job_id = int(row["id"])
            updated = connection.execute(
                """
                UPDATE dream_jobs
                SET status='processing', attempt_count=attempt_count+1,
                    updated_at=?, last_error=NULL
                WHERE id=? AND status='pending'
                """,
                (now, job_id),
            )
            if updated.rowcount != 1:
                return None
            claimed = connection.execute(
                "SELECT * FROM dream_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
        return self._row_to_job(claimed) if claimed is not None else None

    def retry_failed(self, *, max_attempts: int, limit: int = 20) -> int:
        scope_clause, parameters = snapshot_sql_filter("authority_json")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id FROM dream_jobs
                WHERE status='failed' AND attempt_count < ?
                """ + scope_clause + """
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (max_attempts, *parameters, limit),
            ).fetchall()
            ids = [int(row["id"]) for row in rows]
            for job_id in ids:
                connection.execute(
                    """
                    UPDATE dream_jobs
                    SET status='pending', updated_at=?
                    WHERE id=?
                    """,
                    (now, job_id),
                )
        return len(ids)

    def requeue_all_failed(self, *, limit: int = 100) -> int:
        """Reset failed dead-letter jobs back to pending with zeroed attempt count."""
        scope_clause, parameters = snapshot_sql_filter("authority_json")
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id FROM dream_jobs
                WHERE status='failed'
                """ + scope_clause + """
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (*parameters, limit),
            ).fetchall()
            ids = [int(row["id"]) for row in rows]
            for job_id in ids:
                connection.execute(
                    """
                    UPDATE dream_jobs
                    SET status='pending',
                        attempt_count=0,
                        last_error=NULL,
                        available_at=0,
                        updated_at=?
                    WHERE id=?
                    """,
                    (now, job_id),
                )
        return len(ids)

    def recover_processing(self, *, max_attempts: int) -> int:
        scope_clause, parameters = snapshot_sql_filter("authority_json")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, attempt_count FROM dream_jobs WHERE status='processing'" + scope_clause,
                parameters,
            ).fetchall()
            for row in rows:
                status = "pending" if int(row["attempt_count"]) < max_attempts else "failed"
                connection.execute(
                    """
                    UPDATE dream_jobs
                    SET status=?, last_error='worker_restarted', updated_at=?
                    WHERE id=?
                    """,
                    (status, now, int(row["id"])),
                )
        return len(rows)

    def save_stage(
        self,
        job_id: int,
        *,
        stage: str,
        request_id: str,
        request_json: str,
        evidence_digest: str,
        dream_run_id: str | None = None,
    ) -> None:
        """Record or advance the job's durable stage checkpoint.

        ``dream_run_id`` is sticky: a later save that omits it keeps the value
        already recorded, because the run identity must not change on resume.
        """
        self.assert_visible(job_id)
        if stage not in DREAM_STAGE_VALUES:
            raise ValueError(f"unknown dream job stage: {stage!r}")
        value = request_id.strip()
        if not value:
            raise ValueError("stage request_id must not be empty")
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO dream_job_stages (
                    job_id, stage, request_id, dream_run_id, request_json,
                    evidence_digest, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    stage=excluded.stage,
                    request_id=excluded.request_id,
                    dream_run_id=COALESCE(
                        excluded.dream_run_id, dream_job_stages.dream_run_id
                    ),
                    request_json=excluded.request_json,
                    evidence_digest=excluded.evidence_digest,
                    updated_at=excluded.updated_at
                """,
                (
                    job_id, stage, value, dream_run_id, request_json,
                    evidence_digest, now,
                ),
            )

    def get_stage(self, job_id: int) -> DreamJobStage | None:
        self.assert_visible(job_id)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM dream_job_stages WHERE job_id=?", (job_id,),
            ).fetchone()
        if row is None:
            return None
        stage = str(row["stage"])
        if stage not in DREAM_STAGE_VALUES:
            # Fail closed: an unknown checkpoint cannot be resumed safely and
            # silently restarting would re-spend the whole run.
            raise ValueError(f"unknown dream job stage in storage: {stage!r}")
        return DreamJobStage(
            job_id=int(row["job_id"]),
            stage=stage,
            request_id=str(row["request_id"]),
            dream_run_id=(
                str(row["dream_run_id"]) if row["dream_run_id"] is not None else None
            ),
            request_json=str(row["request_json"]),
            evidence_digest=str(row["evidence_digest"]),
            updated_at=str(row["updated_at"]),
        )

    def clear_stage(self, job_id: int) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM dream_job_stages WHERE job_id=?", (job_id,))

    def prune_stages(self) -> int:
        """Drop checkpoints whose job is terminal; resumed ones are kept."""
        with self._connect() as connection:
            deleted = connection.execute(
                """
                DELETE FROM dream_job_stages WHERE job_id IN (
                    SELECT id FROM dream_jobs
                    WHERE status IN ('processed', 'failed', 'requeue_exhausted')
                )
                """
            )
        return int(deleted.rowcount or 0)

    def assert_visible(self, job_id: int) -> None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT authority_json FROM dream_jobs WHERE id=?", (job_id,),
            ).fetchone()
        if row is None or not snapshot_visible(row["authority_json"]):
            raise KeyError(job_id)

    def mark_processing(self, job_id: int) -> bool:
        self.assert_visible(job_id)
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE dream_jobs
                SET status='processing', attempt_count=attempt_count+1,
                    updated_at=?, last_error=NULL
                WHERE id=? AND status='pending'
                """,
                (now, job_id),
            )
        return updated.rowcount == 1

    def defer(self, job_id: int, *, retry_after: int) -> None:
        self.assert_visible(job_id)
        with self._connect() as connection:
            connection.execute("""
                UPDATE dream_jobs SET status='pending', available_at=?,
                    attempt_count=MAX(attempt_count-1, 0), last_error='quota_exceeded',
                    updated_at=? WHERE id=? AND status='processing'
            """, (time.time() + retry_after, datetime.now(UTC).isoformat(), job_id))

    def mark_processed(self, job_id: int) -> None:
        self._update_status(job_id, "processed")

    def mark_failed(self, job_id: int, error: str) -> None:
        self.assert_visible(job_id)
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE dream_jobs
                SET status='failed', last_error=?, updated_at=?
                WHERE id=?
                """,
                (error[:1000], now, job_id),
            )

    def retry(self, job_id: int) -> None:
        self._update_status(job_id, "pending")

    def _update_status(self, job_id: int, status: str, *, increment_attempt: bool = False) -> None:
        self.assert_visible(job_id)
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            if increment_attempt:
                connection.execute(
                    """
                    UPDATE dream_jobs
                    SET status=?, attempt_count=attempt_count+1, updated_at=?, last_error=NULL
                    WHERE id=?
                    """,
                    (status, now, job_id),
                )
            else:
                connection.execute(
                    """
                    UPDATE dream_jobs
                    SET status=?, updated_at=?
                    WHERE id=?
                    """,
                    (status, now, job_id),
                )

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> DreamJob:
        return DreamJob(
            id=int(row["id"]),
            session_id=str(row["session_id"]),
            topics=list(json.loads(row["topics_json"])),
            status=str(row["status"]),
            attempt_count=int(row["attempt_count"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            last_error=row["last_error"],
            authority_json=row["authority_json"],
            requeue_count=int(row["requeue_count"]),
        )
