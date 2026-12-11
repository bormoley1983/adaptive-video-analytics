"""Source validation job routes.

POST /source-validations  — submit a validation job (configurator/admin)
GET  /source-validations/{job_id} — poll job status (same tenant)
POST /source-validations/{job_id}/cancel — cancel a queued/running job
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request

from ..application.access import AccessDenied, GrantLookupError, require_camera_access
from ..application.identity import CallerIdentity
from ..application.mutation import IdempotencyKeyReused, RequestInProgress, compute_fingerprint
from ..application.source_validation import (
    TERMINAL_STATUSES,
    SourceValidationJob,
    SourceValidationStatus,
    job_expires_at,
    make_job_id,
    source_ref_hash,
)
from .auth import reject_authentication
from .dto_source_validation import (
    SourceValidationJobResponse,
    SourceValidationRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _caller(request: Request) -> CallerIdentity:
    """Authenticated caller for this application's identity policy."""
    from .auth import create_auth_dependency

    policy = request.app.state.identity_policy
    if policy is None:
        reject_authentication(
            "authentication_unavailable", "Authentication is not configured"
        )
    return create_auth_dependency(policy)(request)


def _problem(status: int, code: str, detail: str, headers: dict | None = None) -> HTTPException:
    """Build an RFC 9457 problem detail."""
    title = {
        400: "Bad Request",
        403: "Forbidden",
        404: "Not Found",
        409: "Conflict",
        422: "Unprocessable Entity",
        429: "Too Many Requests",
    }.get(status, "Error")
    return HTTPException(
        status_code=status,
        detail={"type": "about:blank", "title": title, "status": status,
                "code": code, "detail": detail},
        headers=headers,
    )


def _key_hash(namespace: str, key: str) -> str:
    """SHA-256 hex digest of the idempotency key."""
    return hashlib.sha256(
        json.dumps([namespace, key], separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _namespace(caller: CallerIdentity) -> str:
    """Caller scope for idempotency key namespacing (tenant:subject)."""
    return json.dumps([caller.tenant, caller.subject], separators=(",", ":"))


def _job_to_response(job: SourceValidationJob) -> SourceValidationJobResponse:
    """Map a job row to the wire DTO. Never includes source_ref_hash."""
    return SourceValidationJobResponse(
        job_id=job.job_id,
        status=job.status.value,
        camera_id=job.camera_id,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        result=job.result,
        error_code=job.error_code,
        error_detail=job.error_detail,
    )


def _require_configurator_or_admin(caller: CallerIdentity) -> None:
    """Enforce configurator or admin role for job creation."""
    if not ({"configurator", "admin"} & caller.roles):
        reject_authentication(
            "insufficient_role", "configurator or admin role required"
        )


def _authorize_job(job: SourceValidationJob, caller: CallerIdentity, state: object) -> None:
    """Enforce current role and camera access for every job operation."""
    if not ({"admin", "configurator", "viewer", "operator"} & caller.roles):
        raise _problem(404, "not_found", "job not found")
    if job.camera_id is None:
        if not ({"admin", "configurator"} & caller.roles):
            raise _problem(404, "not_found", "job not found")
        return
    try:
        require_camera_access(state.grant_repository, job.camera_id, caller)
    except (AccessDenied, GrantLookupError):
        raise _problem(404, "not_found", "job not found") from None


async def _rollback(txn) -> None:
    try:
        await asyncio.shield(txn.rollback())
    except Exception:  # noqa: BLE001
        logger.warning("Source validation rollback failed")


async def _mutate(request: Request, caller: CallerIdentity, body: dict | None,
                  status: int, action) -> SourceValidationJobResponse:
    state = request.app.state
    factory = getattr(state, "mutation_txn", None)
    admission = getattr(state, "mutation_admission", None)
    if factory is None or admission is None:
        raise _problem(503, "source_validation_unavailable", "Transactional mutation is unavailable")
    if not admission.try_acquire():
        raise _problem(409, "request_in_progress", "Mutation capacity exhausted; retry")
    try:
        txn = factory.new_transaction("source_validation")
    except BaseException:
        admission.release()
        raise
    namespace = _namespace(caller)
    key_hash = _key_hash(namespace, request.state.idempotency_key)
    fingerprint = compute_fingerprint(request.method, request.url.path, body=body, if_match=None)
    try:
        await txn.begin()
        is_new, replay = await txn.claim_key(namespace, key_hash, fingerprint)
        if not is_new:
            await txn.rollback()
            return SourceValidationJobResponse(**replay.body)
        response = await action(txn)
        await txn.store_completed(key_hash, status, response.model_dump(mode="json"), None)
        await txn.commit()
        return response
    except IdempotencyKeyReused:
        await _rollback(txn)
        raise _problem(409, "idempotency_key_reused", "Idempotency key reused") from None
    except RequestInProgress:
        await _rollback(txn)
        raise _problem(409, "request_in_progress", "Mutation is in progress; retry") from None
    except BaseException:
        await _rollback(txn)
        raise
    finally:
        admission.release()


@router.post("/source-validations", status_code=202)
async def create_source_validation(
    body: SourceValidationRequest,
    request: Request,
    caller: CallerIdentity = Depends(_caller),  # noqa: B008
) -> SourceValidationJobResponse:
    """Submit a source validation job (configurator/admin).

    Stored-source jobs: camera_id must reference an existing camera with a
    source_ref. Proposed-source jobs: source_ref is validated directly.
    Returns 202 with the queued job. Idempotent via ADR-20.
    """
    _require_configurator_or_admin(caller)

    # Validate exactly one of camera_id / source_ref.
    try:
        body.validate_exclusive()
    except ValueError as exc:
        raise _problem(422, "invalid_request", str(exc)) from exc

    state = request.app.state
    sv_repo = state.source_validation_repo
    if sv_repo is None:
        raise _problem(
            502, "source_validation_unavailable",
            "Source validation service is not configured",
        )

    if not getattr(state, "source_validation_available", False):
        raise _problem(503, "source_validation_unavailable", "Source validation is not configured")

    # Determine camera_id and source_ref for the job.
    camera_id: str | None = None
    site_id: str | None = None
    ref_to_hash: str | None = None

    if body.camera_id is not None:
        # Stored-source job: verify camera exists and has a source_ref.
        camera_repo = state.camera_repository
        if camera_repo is None:
            raise _problem(
                502, "camera_registry_unavailable",
                "Camera registry is not configured",
            )
        camera = camera_repo.get_camera(body.camera_id)
        if camera is None or camera.source_ref is None:
            raise _problem(
                404, "not_found",
                "camera not found",
            )
        # Enforce camera access (tenant isolation even for admins).
        try:
            require_camera_access(state.grant_repository, body.camera_id, caller)
        except (AccessDenied, GrantLookupError):
            raise _problem(404, "not_found", "camera not found") from None
        camera_id = body.camera_id
        site_id = camera.site_id
        ref_to_hash = camera.source_ref
    else:
        # Proposed-source job: creator-scoped.
        ref_to_hash = body.source_ref

    assert ref_to_hash is not None
    ref_hash = source_ref_hash(ref_to_hash)

    now = datetime.now(UTC)
    job = SourceValidationJob(
        job_id=make_job_id(), tenant_id=caller.tenant, site_id=site_id,
        camera_id=camera_id, created_by_subject=caller.subject,
        status=SourceValidationStatus.QUEUED,
        probe_deadline_s=getattr(state, "sv_probe_deadline_s", 30.0),
        created_at=now, expires_at=job_expires_at(now),
    )

    async def create(txn):
        inserted = await txn.insert_source_validation(job, ref_hash, ref_to_hash, state.sv_queue_limit)
        if not inserted:
            raise _problem(429, "queue_full", "Source validation queue is full; retry later",
                           headers={"Retry-After": "5"})
        return _job_to_response(job)

    return await _mutate(request, caller, body.model_dump(), 202, create)


@router.get("/source-validations/{job_id}", response_model=SourceValidationJobResponse)
def get_source_validation(
    job_id: str,
    request: Request,
    caller: CallerIdentity = Depends(_caller),  # noqa: B008
) -> SourceValidationJobResponse:
    """Poll a source validation job (same tenant as the job row).

    Viewer/operator on camera-bound jobs requires a still-current grant at
    read time. Revocation → immediate 404 even for in-flight jobs.
    """
    state = request.app.state
    sv_repo = state.source_validation_repo
    if sv_repo is None:
        raise _problem(
            502, "source_validation_unavailable",
            "Source validation service is not configured",
        )

    job = sv_repo.get_job(job_id, caller.tenant)
    if job is None:
        raise _problem(404, "not_found", "job not found")

    _authorize_job(job, caller, state)

    return _job_to_response(job)


@router.post("/source-validations/{job_id}/cancel", status_code=200)
async def cancel_source_validation(
    job_id: str,
    request: Request,
    caller: CallerIdentity = Depends(_caller),  # noqa: B008
) -> SourceValidationJobResponse:
    """Cancel a job through the same transactional replay mechanism as creation."""
    state = request.app.state
    sv_repo = getattr(state, "source_validation_repo", None)
    if sv_repo is None:
        raise _problem(503, "source_validation_unavailable", "Source validation is not configured")
    job = sv_repo.get_job(job_id, caller.tenant)
    if job is None:
        raise _problem(404, "not_found", "job not found")
    _require_configurator_or_admin(caller)
    _authorize_job(job, caller, state)

    async def cancel(txn):
        if job.status == SourceValidationStatus.CANCELLED:
            return _job_to_response(job)
        if job.status in TERMINAL_STATUSES:
            raise _problem(409, "job_terminal", "job is already terminal")
        if job.status == SourceValidationStatus.CANCELLATION_REQUESTED:
            return _job_to_response(job)
        updated = await txn.cancel_source_validation(job_id, caller.tenant)
        if updated is None:
            raise _problem(409, "request_in_progress", "job state changed; retry")
        status, finished_at = updated
        return _job_to_response(replace(job, status=SourceValidationStatus(status),
                                        finished_at=finished_at))

    return await _mutate(request, caller, None, 200, cancel)
