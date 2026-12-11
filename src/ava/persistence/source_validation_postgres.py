"""PostgreSQL repository for source validation jobs."""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from psycopg_pool import ConnectionPool

from ..application.source_validation import (
    SourceValidationJob,
    SourceValidationStatus,
)

logger = logging.getLogger(__name__)


class PostgresSourceValidationRepository:
    """CRUD and dispatcher operations for source_validations."""

    EXPECTED_REVISION = "0006"

    def __init__(self, dsn: str, *, pool_min: int = 1, pool_max: int = 4) -> None:
        self._dsn = dsn
        pool = ConnectionPool(
            conninfo=dsn, min_size=pool_min, max_size=pool_max, name="ava-source-validation"
        )
        try:
            with pool.connection() as conn:
                conn.execute("SELECT 1")
        except Exception:
            pool.close()
            raise
        self._pool = pool

    def check_schema(self) -> None:
        """Verify the source_validations table exists (revision >= 0006)."""
        from psycopg import errors as pg_errors

        with self._pool.connection() as conn:
            try:
                row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            except pg_errors.UndefinedTable:
                raise RuntimeError(
                    "Database schema is not migrated. "
                    "Run 'alembic upgrade head' before starting AVA."
                ) from None
        if row is None or row[0] != self.EXPECTED_REVISION:
            current = row[0] if row else None
            raise RuntimeError(
                f"Database schema is at revision {current!r} but the "
                f"source validation repository expects {self.EXPECTED_REVISION!r}. "
                "Run 'alembic upgrade head' to apply pending migrations."
            )

    def insert_job_with_hash(
        self,
        job: SourceValidationJob,
        source_ref_hash: str,
        source_ref: str,
    ) -> None:
        """Insert a new queued job row with an explicit source_ref_hash."""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO source_validations ("
                "  job_id, tenant_id, site_id, camera_id, source_ref_hash, source_ref,"
                "  created_by_subject, status, probe_deadline_s,"
                "  created_at, expires_at"
                ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    job.job_id,
                    job.tenant_id,
                    job.site_id,
                    job.camera_id,
                    source_ref_hash,
                    source_ref,
                    job.created_by_subject,
                    job.status.value,
                    job.probe_deadline_s,
                    job.created_at,
                    job.expires_at,
                ),
            )

    def get_job(self, job_id: str, tenant_id: str) -> SourceValidationJob | None:
        """Fetch a job by ID, scoped to the caller's tenant."""
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT job_id, tenant_id, site_id, camera_id, created_by_subject,"
                "  status, probe_deadline_s, result, error_code, error_detail,"
                "  created_at, started_at, finished_at, expires_at, requeue_count"
                " FROM source_validations WHERE job_id = %s AND tenant_id = %s",
                (job_id, tenant_id),
            ).fetchone()
        if row is None:
            return None
        return _row_to_job(row)

    def claim_oldest_queued(
        self,
        lease_seconds: float,
    ) -> SourceValidationJob | None:
        """Atomically claim the oldest queued job (CAS). Returns None if none."""
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE source_validations SET"
                "  status = 'running', claim_token = %s,"
                "  started_at = clock_timestamp(),"
                "  claim_lease_expires_at = clock_timestamp() + (%s || ' seconds')::interval"
                " WHERE job_id = ("
                "   SELECT job_id FROM source_validations"
                "   WHERE status = 'queued'"
                "   ORDER BY created_at ASC LIMIT 1"
                " ) AND status = 'queued'"
                " RETURNING job_id, tenant_id, site_id, camera_id, created_by_subject,"
                "   status, probe_deadline_s, result, error_code, error_detail,"
                "   created_at, started_at, finished_at, expires_at, requeue_count, claim_token",
                (uuid.uuid4().hex, str(lease_seconds)),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return _row_to_job(row)

    def release_unstarted_claim(self, job_id: str, claim_token: str) -> bool:
        """Release an unstarted claim, honoring a concurrent cancellation."""
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE source_validations SET "
                "status = CASE WHEN status = 'cancellation_requested' THEN 'cancelled' ELSE 'queued' END, "
                "finished_at = CASE WHEN status = 'cancellation_requested' THEN clock_timestamp() ELSE NULL END, "
                "started_at = NULL, claim_token = NULL, claim_lease_expires_at = NULL "
                "WHERE job_id = %s AND claim_token = %s AND status IN ('running', 'cancellation_requested')",
                (job_id, claim_token),
            )
            return cur.rowcount == 1

    def get_claim_state(self, job_id: str, claim_token: str) -> str | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT status FROM source_validations WHERE job_id = %s AND claim_token = %s",
                (job_id, claim_token),
            ).fetchone()
        return row[0] if row else None

    def get_claim_source_ref(self, job_id: str, claim_token: str) -> str | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT source_ref FROM source_validations WHERE job_id = %s AND claim_token = %s AND status = 'running'",
                (job_id, claim_token),
            ).fetchone()
        return row[0] if row else None

    def mark_succeeded(self, job_id: str, claim_token: str, result: dict[str, Any]) -> bool:
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE source_validations SET status = 'succeeded', result = %s::jsonb, "
                "finished_at = clock_timestamp(), claim_lease_expires_at = NULL, claim_token = NULL "
                "WHERE job_id = %s AND claim_token = %s AND status = 'running'",
                (json.dumps(result), job_id, claim_token),
            )
            return cur.rowcount == 1

    def mark_failed(self, job_id: str, claim_token: str, error_code: str, error_detail: str) -> bool:
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE source_validations SET status = 'failed', error_code = %s, error_detail = %s, "
                "finished_at = clock_timestamp(), claim_lease_expires_at = NULL, claim_token = NULL "
                "WHERE job_id = %s AND claim_token = %s AND status = 'running'",
                (error_code, error_detail, job_id, claim_token),
            )
            return cur.rowcount == 1

    def mark_cancelled(self, job_id: str, claim_token: str) -> bool:
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE source_validations SET status = 'cancelled', finished_at = clock_timestamp(), "
                "claim_lease_expires_at = NULL, claim_token = NULL "
                "WHERE job_id = %s AND claim_token = %s AND status = 'cancellation_requested'",
                (job_id, claim_token),
            )
            return cur.rowcount == 1

    def request_cancellation(self, job_id: str) -> bool:
        """Set cancellation_requested on a running job. True if updated."""
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE source_validations SET status = 'cancellation_requested'"
                " WHERE job_id = %s AND status = 'running'",
                (job_id,),
            )
            return cur.rowcount > 0

    def cancel_queued(self, job_id: str) -> bool:
        """Cancel a queued job directly. True if updated."""
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE source_validations SET"
                "  status = 'cancelled', finished_at = clock_timestamp()"
                " WHERE job_id = %s AND status = 'queued'",
                (job_id,),
            )
            return cur.rowcount > 0

    def requeue_stale_running(self, max_requeues: int = 3) -> int:
        """Requeue running jobs whose lease has expired. Returns count requeued."""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                "UPDATE source_validations SET status = 'cancelled', finished_at = clock_timestamp(), "
                "claim_lease_expires_at = NULL, claim_token = NULL "
                "WHERE status = 'cancellation_requested' AND claim_lease_expires_at < clock_timestamp()"
            )
            # Requeue stale jobs that haven't exceeded max_requeues.
            cur = conn.execute(
                "UPDATE source_validations SET"
                "  status = 'queued',"
                "  started_at = NULL,"
                "  claim_lease_expires_at = NULL, claim_token = NULL,"
                "  requeue_count = requeue_count + 1"
                " WHERE status = 'running'"
                "   AND claim_lease_expires_at IS NOT NULL"
                "   AND claim_lease_expires_at < clock_timestamp()"
                "   AND requeue_count < %s",
                (max_requeues,),
            )
            # Mark jobs that exceeded max_requeues as failed/internal.
            conn.execute(
                "UPDATE source_validations SET"
                "  status = 'failed', error_code = 'internal',"
                "  error_detail = 'Exceeded maximum requeue attempts.',"
                "  finished_at = clock_timestamp(),"
                "  claim_lease_expires_at = NULL, claim_token = NULL"
                " WHERE status = 'running'"
                "   AND claim_lease_expires_at IS NOT NULL"
                "   AND claim_lease_expires_at < clock_timestamp()"
                "   AND requeue_count >= %s",
                (max_requeues,),
            )
            return cur.rowcount

    def count_queued(self) -> int:
        """Count currently queued jobs (per-process limit check)."""
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM source_validations WHERE status = 'queued'"
            ).fetchone()
        return row[0] if row else 0

    def purge_expired(self) -> int:
        """Delete terminal jobs past their expiry. Returns count purged."""
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "DELETE FROM source_validations"
                " WHERE status IN ('succeeded', 'failed', 'cancelled')"
                "   AND expires_at < clock_timestamp()"
            )
            return cur.rowcount

    def close(self) -> None:
        self._pool.close()


def _row_to_job(row: tuple) -> SourceValidationJob:
    (
        job_id,
        tenant_id,
        site_id,
        camera_id,
        created_by_subject,
        status_str,
        probe_deadline_s,
        result_raw,
        error_code,
        error_detail,
        created_at,
        started_at,
        finished_at,
        expires_at,
        requeue_count,
        *claim_token,
    ) = row
    result = json.loads(result_raw) if isinstance(result_raw, str) else result_raw
    return SourceValidationJob(
        job_id=job_id,
        tenant_id=tenant_id,
        site_id=site_id,
        camera_id=camera_id,
        created_by_subject=created_by_subject,
        status=SourceValidationStatus(status_str),
        probe_deadline_s=probe_deadline_s or 30.0,
        created_at=created_at,
        started_at=started_at,
        finished_at=finished_at,
        expires_at=expires_at,
        result=result,
        error_code=error_code,
        error_detail=error_detail,
        requeue_count=requeue_count or 0,
        claim_token=claim_token[0] if claim_token else None,
    )
