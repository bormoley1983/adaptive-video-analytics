"""PostgreSQL pool and request-local mutation transactions."""
from __future__ import annotations

import hashlib
import json
from typing import Any

import psycopg
from psycopg_pool import AsyncConnectionPool

from ..application.mutation import (
    REPRESENTATION_VERSION,
    IdempotencyKeyReused,
    MutationResult,
    MutationScope,
    RequestInProgress,
    TargetNotFound,
    TargetState,
    make_etag,
)


def scope_lock_key(scope: MutationScope) -> tuple[int, int]:
    digest = hashlib.sha256(scope.key.encode()).digest()
    return (int.from_bytes(digest[:4], "big", signed=True),
            int.from_bytes(digest[4:8], "big", signed=True))


def lock_camera(conn, camera_id: str) -> None:
    """Serialize non-HTTP writers with API mutations."""
    conn.execute("SELECT pg_advisory_xact_lock(%s, %s)",
                 scope_lock_key(MutationScope(f"camera:{camera_id}")))


class PostgresMutationTransaction:
    """Own a shared pool; create independent transactions for each request."""

    def __init__(self, dsn: str, *, pool_min: int = 1, pool_max: int = 4) -> None:
        self.pool_max = pool_max
        self._pool = AsyncConnectionPool(dsn, min_size=pool_min, max_size=pool_max,
                                         name="ava-mutation", open=False)

    async def open(self) -> None:
        await self._pool.open(wait=True)

    async def close(self) -> None:
        await self._pool.close()

    def new_transaction(self, operation: str):
        return _MutationTransaction(self._pool, operation)


class _MutationTransaction:
    def __init__(self, pool, operation: str) -> None:
        self._pool = pool
        self._operation = operation
        self._conn = None

    async def begin(self) -> None:
        self._conn = await self._pool.getconn()
        try:
            await self._conn.execute("SET LOCAL lock_timeout = '5s'")
        except BaseException:
            await self.rollback()
            raise

    async def _execute(self, sql: str, params=()):
        try:
            return await self._conn.execute(sql, params)
        except psycopg.errors.LockNotAvailable as exc:
            raise RequestInProgress("mutation lock timeout") from exc

    async def claim_key(self, namespace: str, key_hash: str, fingerprint: str):
        self._namespace = namespace
        cur = await self._execute(
            "INSERT INTO idempotency_keys (key_hash, namespace, fingerprint, status, "
            "created_at, expires_at) VALUES (%s, %s, %s, 'pending', clock_timestamp(), "
            "clock_timestamp() + interval '1 hour') "
            "ON CONFLICT (key_hash) DO UPDATE SET namespace = EXCLUDED.namespace, "
            "fingerprint = EXCLUDED.fingerprint, status = 'pending', response_status = NULL, "
            "response_body = NULL, etag = NULL, created_at = EXCLUDED.created_at, "
            "expires_at = EXCLUDED.expires_at "
            "WHERE idempotency_keys.expires_at <= clock_timestamp() RETURNING key_hash",
            (key_hash, namespace, fingerprint),
        )
        if await cur.fetchone() is not None:
            return True, None
        cur = await self._execute(
            "SELECT fingerprint, status, response_status, response_body, etag "
            "FROM idempotency_keys WHERE key_hash = %s AND namespace = %s",
            (key_hash, namespace),
        )
        row = await cur.fetchone()
        if row is None:
            raise RequestInProgress("claim ownership unavailable")
        stored_fp, status, response_status, body, etag = row
        if stored_fp != fingerprint:
            raise IdempotencyKeyReused()
        if status != "completed":
            raise RequestInProgress("unfinished claim")
        return False, MutationResult(response_status, body, etag, is_replay=True)

    async def lock_scope(self, scope: MutationScope) -> None:
        await self._execute("SELECT pg_advisory_xact_lock(%s, %s)", scope_lock_key(scope))

    async def insert_source_validation(self, job, ref_hash: str, source_ref: str, queue_limit: int) -> bool:
        """Atomically enforce queue capacity and insert on the claim connection."""
        await self.lock_scope(MutationScope("source-validation:queue"))
        cur = await self._execute(
            "SELECT count(*) FROM source_validations WHERE status = 'queued'"
        )
        if (await cur.fetchone())[0] >= queue_limit:
            return False
        await self._execute(
            "INSERT INTO source_validations (job_id, tenant_id, site_id, camera_id, "
            "source_ref_hash, source_ref, created_by_subject, status, probe_deadline_s, created_at, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (job.job_id, job.tenant_id, job.site_id, job.camera_id, ref_hash, source_ref,
             job.created_by_subject, job.status.value, job.probe_deadline_s,
             job.created_at, job.expires_at),
        )
        return True

    async def cancel_source_validation(self, job_id: str, tenant_id: str):
        """Transition a current job and return its resulting state and timestamp."""
        cur = await self._execute(
            "UPDATE source_validations SET "
            "status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE 'cancellation_requested' END, "
            "finished_at = CASE WHEN status = 'queued' THEN clock_timestamp() ELSE finished_at END "
            "WHERE job_id = %s AND tenant_id = %s AND status IN ('queued', 'running') "
            "RETURNING status, finished_at",
            (job_id, tenant_id),
        )
        return await cur.fetchone()

    async def read_target(self, camera_id: str) -> TargetState:
        if self._operation.startswith("grant_"):
            cur = await self._execute(
                "SELECT g.site_id, g.tenant_ids, g.updated_at, c.revision "
                "FROM camera_grants g JOIN cameras c USING (camera_id) WHERE camera_id = %s",
                (camera_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return TargetState(False)
            site, tenants, updated, revision = row
            data = {"camera_id": camera_id, "site_id": site,
                    "tenant_ids": sorted(tenants), "updated_at": updated.isoformat()}
            kind = "grant"
        else:
            cur = await self._execute(
                "SELECT site_id, deleted_at, updated_at, revision, display_name "
                "FROM cameras WHERE camera_id = %s",
                (camera_id,),
            )
            row = await cur.fetchone()
            if row is None:
                # camera_put allows creation of absent targets;
                # camera_patch and camera_delete require an existing row.
                if self._operation == "camera_put":
                    return TargetState(False)
                raise TargetNotFound(camera_id)
            site, deleted, updated, revision, display_name = row
            data = {"camera_id": camera_id, "site_id": site,
                    "deleted_at": deleted.isoformat() if deleted else None,
                    "updated_at": updated.isoformat(),
                    "display_name": display_name}
            kind = "camera"
        return TargetState(True, revision,
                           make_etag(kind, camera_id, REPRESENTATION_VERSION, revision), data)

    async def apply_mutation(self, camera_id: str, operation: str, params: dict[str, Any]):
        if operation == "grant_put":
            await self._execute(
                "INSERT INTO cameras (camera_id, site_id) VALUES (%s, %s) "
                "ON CONFLICT (camera_id) DO UPDATE SET site_id = EXCLUDED.site_id, "
                "deleted_at = NULL, updated_at = now(), revision = cameras.revision + 1",
                (camera_id, params.get("site_id")),
            )
            await self._execute(
                "INSERT INTO camera_grants (camera_id, site_id, tenant_ids) VALUES (%s, %s, %s) "
                "ON CONFLICT (camera_id) DO UPDATE SET site_id = EXCLUDED.site_id, "
                "tenant_ids = EXCLUDED.tenant_ids, updated_at = now()",
                (camera_id, params.get("site_id"), sorted(set(params["tenant_ids"]))),
            )
        elif operation == "grant_delete":
            cur = await self._execute("DELETE FROM camera_grants WHERE camera_id = %s",
                                      (camera_id,))
            if cur.rowcount:
                await self._execute("UPDATE cameras SET revision = revision + 1, "
                                    "updated_at = now() WHERE camera_id = %s", (camera_id,))
            return TargetState(False)
        elif operation == "camera_delete":
            await self._execute(
                "UPDATE cameras SET deleted_at = now(), updated_at = now(), revision = revision + 1 "
                "WHERE camera_id = %s AND deleted_at IS NULL", (camera_id,))
        elif operation == "camera_put":
            # Full upsert: create or re-activate with all provided fields.
            await self._execute(
                "INSERT INTO cameras (camera_id, site_id, display_name, source_ref, deleted_at, updated_at) "
                "VALUES (%s, %s, %s, %s, NULL, now()) "
                "ON CONFLICT (camera_id) DO UPDATE SET "
                "site_id = EXCLUDED.site_id, "
                "display_name = EXCLUDED.display_name, "
                "source_ref = EXCLUDED.source_ref, "
                "deleted_at = NULL, "
                "updated_at = now(), "
                "revision = cameras.revision + 1",
                (camera_id, params.get("site_id"), params.get("display_name"), params.get("source_ref")),
            )
        elif operation == "camera_patch":
            # Partial update: omitted fields keep their value; explicit null
            # clears. _fields_set distinguishes present (even if None) from
            # absent in the JSON body. Only pass a parameter for each field
            # that was explicitly supplied, so the placeholder count matches
            # the parameter count.
            fields_set = params.get("_fields_set", set())
            set_clauses: list[str] = []
            bind_params: list[Any] = []
            if "site_id" in fields_set:
                set_clauses.append("site_id = %s")
                bind_params.append(params.get("site_id"))
            if "display_name" in fields_set:
                set_clauses.append("display_name = %s")
                bind_params.append(params.get("display_name"))
            if "source_ref" in fields_set:
                set_clauses.append("source_ref = %s")
                bind_params.append(params.get("source_ref"))
            set_clauses.append("deleted_at = NULL")
            set_clauses.append("updated_at = now()")
            set_clauses.append("revision = revision + 1")
            bind_params.append(camera_id)
            await self._execute(
                f"UPDATE cameras SET {', '.join(set_clauses)} "
                f"WHERE camera_id = %s",
                tuple(bind_params),
            )
        else:
            raise ValueError(f"unknown mutation: {operation}")
        return await self.read_target(camera_id)

    async def store_completed(self, key_hash: str, status_code: int, body, etag) -> None:
        cur = await self._execute(
            "UPDATE idempotency_keys SET status = 'completed', response_status = %s, "
            "response_body = %s::jsonb, etag = %s, "
            "expires_at = clock_timestamp() + interval '1 hour' "
            "WHERE key_hash = %s AND namespace = %s AND status = 'pending'",
            (status_code, json.dumps(body), etag, key_hash, self._namespace),
        )
        if cur.rowcount != 1:
            raise RuntimeError("mutation lost its idempotency claim")

    async def commit(self) -> None:
        try:
            await self._conn.commit()
        finally:
            await self._release()

    async def rollback(self) -> None:
        if self._conn is not None:
            try:
                await self._conn.rollback()
            finally:
                await self._release()

    async def _release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            await self._pool.putconn(conn)
