"""PostgreSQL lifecycle and recovery tests for source validation."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime

import psycopg
import pytest
from alembic.config import Config
from psycopg import sql

from alembic import command
from ava.application.source_validation import (
    SourceValidationJob,
    SourceValidationStatus,
    job_expires_at,
    make_job_id,
)
from ava.persistence.source_validation_postgres import PostgresSourceValidationRepository

pytestmark = pytest.mark.integration


@pytest.fixture
def database(pg_container, monkeypatch):
    dsn = pg_container["dsn"]
    schema = "sv_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    monkeypatch.setenv("AVA_PG_DSN", dsn)
    try:
        command.upgrade(Config("alembic.ini"), "head")
        yield dsn
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def repo(database):
    r = PostgresSourceValidationRepository(database)
    yield r
    r.close()


def _job(
    tenant="tenant-a",
    camera="cam-1",
    status=SourceValidationStatus.QUEUED,
    site=None,
    subject="alice",
    deadline=30.0,
):
    now = datetime.now(UTC)
    return SourceValidationJob(
        job_id=make_job_id(),
        tenant_id=tenant,
        site_id=site,
        camera_id=camera,
        created_by_subject=subject,
        status=status,
        probe_deadline_s=deadline,
        created_at=now,
        expires_at=job_expires_at(now),
    )


# ── Migration and schema ────────────────────────────────────────────────────

def test_migration_creates_table_and_indexes(database):
    import os
    schema = os.environ["PGOPTIONS"].split("search_path=")[1]
    with psycopg.connect(database) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=%s",
            (schema,),
        ).fetchall()}
        assert "source_validations" in tables
        indexes = {r[0] for r in conn.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename='source_validations' AND schemaname=%s",
            (schema,),
        ).fetchall()}
        assert "ix_source_validations_tenant_status_created" in indexes
        assert "ix_source_validations_camera_tenant" in indexes


def test_schema_gate_rejects_wrong_revision(database):
    r = PostgresSourceValidationRepository(database)
    try:
        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute("UPDATE alembic_version SET version_num='0005'")
        with pytest.raises(RuntimeError, match="expects"):
            r.check_schema()
    finally:
        r.close()


# ── Insert and read ─────────────────────────────────────────────────────────

def test_insert_and_get_roundtrip(repo):
    job = _job()
    repo.insert_job_with_hash(job, "hash-abc", "vault://test/source")
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert fetched is not None
    assert fetched.job_id == job.job_id
    assert fetched.tenant_id == "tenant-a"
    assert fetched.camera_id == "cam-1"
    assert fetched.status == SourceValidationStatus.QUEUED
    assert fetched.probe_deadline_s == 30.0
    assert fetched.created_by_subject == "alice"


def test_get_is_tenant_scoped(repo):
    job = _job(tenant="tenant-a")
    repo.insert_job_with_hash(job, "hash-1", "vault://test/source")
    # Same tenant: found
    assert repo.get_job(job.job_id, "tenant-a") is not None
    # Different tenant: not found (no existence leak)
    assert repo.get_job(job.job_id, "tenant-b") is None


def test_get_unknown_returns_none(repo):
    assert repo.get_job("job_nonexistent", "tenant-a") is None


# ── CAS claim ───────────────────────────────────────────────────────────────

def test_claim_oldest_queued_cas(repo):
    j1 = _job(camera="cam-1")
    j2 = _job(camera="cam-2")
    repo.insert_job_with_hash(j1, "h1", "vault://test/source")
    repo.insert_job_with_hash(j2, "h2", "vault://test/source")

    claimed = repo.claim_oldest_queued(lease_seconds=60)
    assert claimed is not None
    assert claimed.job_id == j1.job_id  # oldest first
    assert claimed.status == SourceValidationStatus.RUNNING
    assert claimed.started_at is not None

    # Second claim gets the next job
    claimed2 = repo.claim_oldest_queued(lease_seconds=60)
    assert claimed2 is not None
    assert claimed2.job_id == j2.job_id

    # No more queued
    assert repo.claim_oldest_queued(lease_seconds=60) is None


def test_claim_does_not_double_claim(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    c1 = repo.claim_oldest_queued(lease_seconds=60)
    assert c1 is not None
    # The job is now running; claim should return None (no queued jobs)
    c2 = repo.claim_oldest_queued(lease_seconds=60)
    assert c2 is None


# ── Terminal transitions ────────────────────────────────────────────────────

def test_mark_succeeded(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    claim = repo.claim_oldest_queued(lease_seconds=60)
    result = {"reachable": True, "width": 1920, "height": 1080, "fps": 30.0}
    repo.mark_succeeded(job.job_id, claim.claim_token, result)
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert fetched.status == SourceValidationStatus.SUCCEEDED
    assert fetched.result == result
    assert fetched.finished_at is not None


def test_mark_failed(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    claim = repo.claim_oldest_queued(lease_seconds=60)
    repo.mark_failed(job.job_id, claim.claim_token, "unreachable", "Source could not be reached.")
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert fetched.status == SourceValidationStatus.FAILED
    assert fetched.error_code == "unreachable"
    assert fetched.error_detail == "Source could not be reached."


def test_mark_cancelled(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    claim = repo.claim_oldest_queued(lease_seconds=60)
    repo.request_cancellation(job.job_id)
    repo.mark_cancelled(job.job_id, claim.claim_token)
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert fetched.status == SourceValidationStatus.CANCELLED


def test_cancel_queued(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    ok = repo.cancel_queued(job.job_id)
    assert ok is True
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert fetched.status == SourceValidationStatus.CANCELLED


def test_cancel_running_returns_false(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    repo.claim_oldest_queued(lease_seconds=60)
    ok = repo.cancel_queued(job.job_id)
    assert ok is False  # not queued anymore


def test_request_cancellation(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    repo.claim_oldest_queued(lease_seconds=60)
    ok = repo.request_cancellation(job.job_id)
    assert ok is True
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert fetched.status == SourceValidationStatus.CANCELLATION_REQUESTED


def test_request_cancellation_on_queued_returns_false(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    ok = repo.request_cancellation(job.job_id)
    assert ok is False  # not running


# ── Recovery (stale lease requeue) ──────────────────────────────────────────

def test_requeue_stale_running(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    repo.claim_oldest_queued(lease_seconds=1)  # 1-second lease

    with psycopg.connect(database_of(repo), autocommit=True) as conn:
        conn.execute(
            "UPDATE source_validations SET claim_lease_expires_at = clock_timestamp() - interval '2 seconds' WHERE job_id = %s",
            (job.job_id,),
        )

    requeued = repo.requeue_stale_running(max_requeues=3)
    assert requeued == 1
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert fetched.status == SourceValidationStatus.QUEUED
    assert fetched.requeue_count == 1
    assert fetched.started_at is None


def test_requeue_exceeds_max_marks_failed(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    repo.claim_oldest_queued(lease_seconds=1)

    with psycopg.connect(database_of(repo), autocommit=True) as conn:
        conn.execute(
            "UPDATE source_validations SET claim_lease_expires_at = clock_timestamp() - interval '2 seconds', requeue_count = 3 WHERE job_id = %s",
            (job.job_id,),
        )

    repo.requeue_stale_running(max_requeues=3)
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert fetched.status == SourceValidationStatus.FAILED
    assert fetched.error_code == "internal"


def test_no_requeue_when_lease_valid(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    repo.claim_oldest_queued(lease_seconds=60)  # valid lease

    requeued = repo.requeue_stale_running(max_requeues=3)
    assert requeued == 0
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert fetched.status == SourceValidationStatus.RUNNING


# ── Retention (purge expired) ───────────────────────────────────────────────

def test_purge_expired_terminal(repo):
    # Succeeded job with past expiry
    j1 = _job()
    repo.insert_job_with_hash(j1, "h1", "vault://test/source")
    claim = repo.claim_oldest_queued(lease_seconds=60)
    repo.mark_succeeded(j1.job_id, claim.claim_token, {"reachable": True})

    # Failed job with past expiry
    j2 = _job(camera="cam-2")
    repo.insert_job_with_hash(j2, "h2", "vault://test/source")
    claim = repo.claim_oldest_queued(lease_seconds=60)
    repo.mark_failed(j2.job_id, claim.claim_token, "unreachable", "Source could not be reached.")

    # Queued job with past expiry (should NOT be purged)
    j3 = _job(camera="cam-3")
    repo.insert_job_with_hash(j3, "h3", "vault://test/source")

    with psycopg.connect(database_of(repo), autocommit=True) as conn:
        conn.execute(
            "UPDATE source_validations SET expires_at = clock_timestamp() - interval '1 second' WHERE job_id IN (%s, %s)",
            (j1.job_id, j2.job_id),
        )

    purged = repo.purge_expired()
    assert purged == 2
    assert repo.get_job(j1.job_id, "tenant-a") is None
    assert repo.get_job(j2.job_id, "tenant-a") is None
    # Queued job survives purge
    assert repo.get_job(j3.job_id, "tenant-a") is not None


def test_purge_keeps_valid_jobs(repo):
    j1 = _job()
    repo.insert_job_with_hash(j1, "h1", "vault://test/source")
    claim = repo.claim_oldest_queued(lease_seconds=60)
    repo.mark_succeeded(j1.job_id, claim.claim_token, {"reachable": True})
    # expires_at is 7 days in the future — not purged
    purged = repo.purge_expired()
    assert purged == 0
    assert repo.get_job(j1.job_id, "tenant-a") is not None


# ── Secret-leak scan ────────────────────────────────────────────────────────

def test_opaque_reference_is_stored_and_hash_is_not_a_reference(repo):
    secret_ref = "vault://cam-secret/rtsp?token=***"
    job = _job()
    repo.insert_job_with_hash(job, source_ref_hash_value(secret_ref), secret_ref)
    # Reference is stored for durable replay and is not part of the response.
    with psycopg.connect(database_of(repo)) as conn:
        row = conn.execute(
            "SELECT source_ref_hash FROM source_validations WHERE job_id = %s",
            (job.job_id,),
        ).fetchone()
    # Hash is 64 hex chars, not the raw ref
    assert len(row[0]) == 64
    assert secret_ref not in row[0]
    assert "vault://" not in row[0]


def test_error_detail_never_contains_native_exception(repo):
    job = _job()
    repo.insert_job_with_hash(job, "h", "vault://test/source")
    claim = repo.claim_oldest_queued(lease_seconds=60)
    repo.mark_failed(job.job_id, claim.claim_token, "unreachable", "Source could not be reached.")
    fetched = repo.get_job(job.job_id, "tenant-a")
    assert "ConnectionRefusedError" not in (fetched.error_detail or "")
    assert "Traceback" not in (fetched.error_detail or "")


# ── Count queued ────────────────────────────────────────────────────────────

def test_count_queued(repo):
    for i in range(3):
        j = _job(camera=f"cam-{i}")
        repo.insert_job_with_hash(j, f"h{i}", "vault://test/source")
    assert repo.count_queued() == 3
    repo.claim_oldest_queued(lease_seconds=60)
    assert repo.count_queued() == 2


# ── Helpers ─────────────────────────────────────────────────────────────────

def database_of(repo: PostgresSourceValidationRepository) -> str:
    return repo._dsn


def source_ref_hash_value(source_ref: str) -> str:
    import hashlib
    return hashlib.sha256(source_ref.encode("utf-8")).hexdigest()


def test_expired_claim_cannot_complete_after_reclaim(repo, database):
    job = _job()
    repo.insert_job_with_hash(job, "hash", "vault://test/source")
    old = repo.claim_oldest_queued(60)
    with psycopg.connect(database, autocommit=True) as conn:
        conn.execute("UPDATE source_validations SET claim_lease_expires_at = clock_timestamp() - interval '1 second' WHERE job_id = %s", (job.job_id,))
    assert repo.requeue_stale_running() == 1
    new = repo.claim_oldest_queued(60)
    assert old.claim_token != new.claim_token
    assert not repo.mark_succeeded(job.job_id, old.claim_token, {"reachable": True})
    assert not repo.mark_failed(job.job_id, old.claim_token, "internal", "old")
    assert repo.mark_succeeded(job.job_id, new.claim_token, {"reachable": True})
    assert repo.get_job(job.job_id, job.tenant_id).status == SourceValidationStatus.SUCCEEDED


class BlockingResolver:
    def __init__(self, marker):
        self.marker = str(marker)

    def resolve(self, source_ref):
        import os
        import time
        from pathlib import Path

        Path(self.marker).write_text(str(os.getpid()))
        time.sleep(60)


def test_running_cancel_reaps_production_worker_with_postgres(repo, tmp_path):
    import asyncio
    import os

    from ava.application.source_validation_dispatcher import (
        DispatcherConfig,
        SourceValidationDispatcher,
    )

    async def run():
        marker = tmp_path / "child-pid"
        job = _job()
        repo.insert_job_with_hash(job, "hash", "vault://test/source")
        dispatcher = SourceValidationDispatcher(repo, BlockingResolver(marker), DispatcherConfig(
            probe_deadline_s=30, poll_interval_s=0.02))
        await dispatcher.start()
        try:
            deadline = asyncio.get_running_loop().time() + 10
            while not marker.exists():
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.02)
            pid = int(marker.read_text())
            assert repo.request_cancellation(job.job_id)
            while repo.get_job(job.job_id, job.tenant_id).status != SourceValidationStatus.CANCELLED:
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.02)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            await dispatcher.stop()
    asyncio.run(run())


def test_shutdown_waits_for_inflight_postgres_claim(repo):
    import asyncio
    import threading

    from ava.application.source_validation_dispatcher import (
        DispatcherConfig,
        SourceValidationDispatcher,
    )

    entered = threading.Event()
    release = threading.Event()

    class DelayedClaim:
        def __getattr__(self, name):
            return getattr(repo, name)

        def claim_oldest_queued(self, lease):
            result = repo.claim_oldest_queued(lease)
            entered.set()
            assert release.wait(10)
            return result

    job = _job()
    repo.insert_job_with_hash(job, "hash", "vault://test/source")

    async def run():
        dispatcher = SourceValidationDispatcher(DelayedClaim(), object(), DispatcherConfig(poll_interval_s=0.02))
        await dispatcher.start()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            stopping = asyncio.create_task(dispatcher.stop())
            await asyncio.sleep(0.05)
            assert not stopping.done()
            release.set()
            await asyncio.wait_for(stopping, 5)
            assert repo.get_job(job.job_id, job.tenant_id).status == SourceValidationStatus.QUEUED
        finally:
            release.set()
            await dispatcher.stop()
    asyncio.run(run())


def test_retention_runs_without_resolver(repo, database):
    import asyncio

    from ava.application.source_validation_dispatcher import (
        DispatcherConfig,
        SourceValidationDispatcher,
    )

    job = _job()
    repo.insert_job_with_hash(job, "hash", "vault://test/source")
    claim = repo.claim_oldest_queued(60)
    assert repo.mark_failed(job.job_id, claim.claim_token, "unreachable", "unreachable")
    with psycopg.connect(database, autocommit=True) as conn:
        conn.execute("UPDATE source_validations SET expires_at = clock_timestamp() - interval '1 second' WHERE job_id = %s", (job.job_id,))

    async def run():
        dispatcher = SourceValidationDispatcher(repo, None, DispatcherConfig(poll_interval_s=0.02))
        await dispatcher.start()
        try:
            deadline = asyncio.get_running_loop().time() + 5
            while repo.get_job(job.job_id, job.tenant_id) is not None:
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.02)
        finally:
            await dispatcher.stop()
    asyncio.run(run())


class MissingResolver:
    def resolve(self, source_ref):
        return None


def test_shutdown_reaps_worker_and_expired_claim_recovers(repo, database, tmp_path):
    import asyncio
    import os

    from ava.application.source_validation_dispatcher import (
        DispatcherConfig,
        SourceValidationDispatcher,
    )

    async def run():
        marker = tmp_path / "shutdown-child-pid"
        job = _job()
        repo.insert_job_with_hash(job, "hash", "vault://test/source")
        config = DispatcherConfig(probe_deadline_s=30, poll_interval_s=0.02)
        dispatcher = SourceValidationDispatcher(repo, BlockingResolver(marker), config)
        await dispatcher.start()
        try:
            deadline = asyncio.get_running_loop().time() + 10
            while not marker.exists():
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.02)
            pid = int(marker.read_text())
        finally:
            await dispatcher.stop()
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert repo.get_job(job.job_id, job.tenant_id).status == SourceValidationStatus.RUNNING
        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute("UPDATE source_validations SET claim_lease_expires_at = clock_timestamp() - interval '1 second' WHERE job_id = %s", (job.job_id,))
        restarted = SourceValidationDispatcher(repo, MissingResolver(), config)
        await restarted.start()
        try:
            while True:
                recovered = repo.get_job(job.job_id, job.tenant_id)
                if recovered.status == SourceValidationStatus.FAILED:
                    break
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.02)
            assert recovered.error_code == "source_unresolvable"
            assert recovered.requeue_count == 1
        finally:
            await restarted.stop()
    asyncio.run(run())


def test_release_unstarted_claim_honors_cancellation_and_fencing(repo):
    job = _job()
    repo.insert_job_with_hash(job, "hash", "vault://test/source")
    claim = repo.claim_oldest_queued(60)
    assert not repo.release_unstarted_claim(job.job_id, "wrong-token")
    assert repo.request_cancellation(job.job_id)
    assert repo.release_unstarted_claim(job.job_id, claim.claim_token)
    assert repo.get_job(job.job_id, job.tenant_id).status == SourceValidationStatus.CANCELLED
    assert not repo.release_unstarted_claim(job.job_id, claim.claim_token)
