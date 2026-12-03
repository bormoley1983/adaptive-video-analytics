"""Unit tests for F-2-S1 camera create/patch endpoints and contract fixes.

Covers:
  - POST /cameras retry replays 201 (not 409)
  - POST /cameras active-camera check inside transaction (concurrency)
  - PATCH null handling: explicit null clears, omitted keeps
  - source_ref redaction in validation errors
  - ETag representation version bump (v2)
  - PATCH SQL parameter count matches placeholder count
  - PATCH fingerprint distinguishes different field sets
  - Camera ID whitespace rejection
  - Model-level ValueError returns 422 (not 500)
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from ava.api.app import create_app
from ava.application.mutation import (
    REPRESENTATION_VERSION,
    CameraAlreadyActive,
    MutationResult,
    MutationScope,
    TargetState,
    execute_idempotent_mutation,
    make_etag,
)

KEY = "abcdefab-0000-4000-8000-000000000001"


# ---------------------------------------------------------------------------
# ETag representation version
# ---------------------------------------------------------------------------

def test_representation_version_bumped_to_v2():
    """CameraState now includes display_name; ETag must change."""
    assert REPRESENTATION_VERSION == 2


def test_etag_v2_differs_from_v1():
    """A v2 ETag must differ from the v1 ETag for the same camera/revision."""
    etag_v1 = make_etag("camera", "cam-1", 1, 5)
    etag_v2 = make_etag("camera", "cam-1", 2, 5)
    assert etag_v1 != etag_v2


# ---------------------------------------------------------------------------
# POST /cameras: retry replays 201
# ---------------------------------------------------------------------------

def test_camera_put_stores_201_not_200():
    """camera_put must store status 201 so replay preserves the original."""
    txn = AsyncMock()
    txn.claim_key.return_value = (True, None)
    txn.read_target.return_value = TargetState(False)
    txn.apply_mutation.return_value = TargetState(
        True, 1, '"etag"', {"camera_id": "cam-1", "site_id": "s1",
                            "deleted_at": None, "updated_at": "2026-01-01T00:00:00Z",
                            "display_name": "Front"}
    )

    async def run():
        return await execute_idempotent_mutation(
            txn=txn, namespace="caller", key_hash="key", fingerprint="fp",
            scope=MutationScope("camera:cam-1"), camera_id="cam-1",
            operation="camera_put", params={"site_id": "s1"},
        )

    result = asyncio.run(run())
    assert result.status_code == 201
    txn.store_completed.assert_awaited_once()
    stored_status = txn.store_completed.call_args[0][1]
    assert stored_status == 201


def test_camera_put_replay_returns_stored_201():
    """A retry of a successful camera_put replays the stored 201."""
    txn = AsyncMock()
    original = MutationResult(
        201, {"camera_id": "cam-1", "site_id": "s1", "deleted_at": None,
              "updated_at": "2026-01-01T00:00:00Z", "display_name": "Front"},
        '"etag"', is_replay=True,
    )
    txn.claim_key.return_value = (False, original)

    async def run():
        return await execute_idempotent_mutation(
            txn=txn, namespace="caller", key_hash="key", fingerprint="fp",
            scope=MutationScope("camera:cam-1"), camera_id="cam-1",
            operation="camera_put", params={"site_id": "s1"},
        )

    result = asyncio.run(run())
    assert result.status_code == 201
    assert result.is_replay is True
    txn.rollback.assert_awaited_once()
    txn.apply_mutation.assert_not_awaited()


# ---------------------------------------------------------------------------
# POST /cameras: active-camera check inside transaction
# ---------------------------------------------------------------------------

def test_camera_put_active_camera_raises_camera_already_active():
    """When an active camera exists, camera_put raises CameraAlreadyActive."""
    txn = AsyncMock()
    txn.claim_key.return_value = (True, None)
    # Active camera: exists=True, deleted_at=None
    txn.read_target.return_value = TargetState(
        True, 3, '"etag"', {"camera_id": "cam-1", "site_id": "s1",
                            "deleted_at": None, "updated_at": "2026-01-01T00:00:00Z",
                            "display_name": "Front"}
    )

    async def run():
        return await execute_idempotent_mutation(
            txn=txn, namespace="caller", key_hash="key", fingerprint="fp",
            scope=MutationScope("camera:cam-1"), camera_id="cam-1",
            operation="camera_put", params={"site_id": "s1"},
        )

    with pytest.raises(CameraAlreadyActive) as exc_info:
        asyncio.run(run())
    assert exc_info.value.camera_id == "cam-1"
    txn.rollback.assert_awaited_once()
    txn.apply_mutation.assert_not_awaited()


def test_camera_put_soft_deleted_camera_succeeds():
    """When the camera is soft-deleted, camera_put reactivates it."""
    txn = AsyncMock()
    txn.claim_key.return_value = (True, None)
    # Soft-deleted: exists=True, deleted_at is set
    txn.read_target.return_value = TargetState(
        True, 3, '"etag"', {"camera_id": "cam-1", "site_id": "s1",
                            "deleted_at": "2026-01-01T00:00:00Z",
                            "updated_at": "2026-01-01T00:00:00Z",
                            "display_name": "Front"}
    )
    txn.apply_mutation.return_value = TargetState(
        True, 4, '"etag2"', {"camera_id": "cam-1", "site_id": "s1",
                             "deleted_at": None, "updated_at": "2026-01-02T00:00:00Z",
                             "display_name": "Front"}
    )

    async def run():
        return await execute_idempotent_mutation(
            txn=txn, namespace="caller", key_hash="key", fingerprint="fp",
            scope=MutationScope("camera:cam-1"), camera_id="cam-1",
            operation="camera_put", params={"site_id": "s1"},
        )

    result = asyncio.run(run())
    assert result.status_code == 201
    txn.apply_mutation.assert_awaited_once()
    txn.commit.assert_awaited_once()


def test_camera_put_absent_camera_succeeds():
    """When the camera never existed, camera_put creates it."""
    txn = AsyncMock()
    txn.claim_key.return_value = (True, None)
    txn.read_target.return_value = TargetState(False)
    txn.apply_mutation.return_value = TargetState(
        True, 1, '"etag"', {"camera_id": "cam-1", "site_id": "s1",
                            "deleted_at": None, "updated_at": "2026-01-01T00:00:00Z",
                            "display_name": None}
    )

    async def run():
        return await execute_idempotent_mutation(
            txn=txn, namespace="caller", key_hash="key", fingerprint="fp",
            scope=MutationScope("camera:cam-1"), camera_id="cam-1",
            operation="camera_put", params={"site_id": "s1"},
        )

    result = asyncio.run(run())
    assert result.status_code == 201
    txn.apply_mutation.assert_awaited_once()


# ---------------------------------------------------------------------------
# PATCH null handling: explicit null clears, omitted keeps
# ---------------------------------------------------------------------------

def test_patch_request_all_null_is_accepted():
    """PATCH with all fields explicitly null is valid (clears all)."""
    from ava.api.dto_events import CameraPatchRequest

    req = CameraPatchRequest(site_id=None, display_name=None, source_ref=None)
    # model_fields_set contains all three because they were explicitly provided
    assert "site_id" in req.model_fields_set
    assert "display_name" in req.model_fields_set
    assert "source_ref" in req.model_fields_set


def test_patch_request_empty_body_rejected():
    """PATCH with no fields at all is rejected."""
    from ava.api.dto_events import CameraPatchRequest

    with pytest.raises(ValueError, match="at least one"):
        CameraPatchRequest()


def test_patch_request_partial_null_accepted():
    """PATCH with some null and some omitted is valid."""
    from ava.api.dto_events import CameraPatchRequest

    req = CameraPatchRequest(site_id=None)
    assert "site_id" in req.model_fields_set
    assert "display_name" not in req.model_fields_set


# ---------------------------------------------------------------------------
# source_ref redaction in validation errors
# ---------------------------------------------------------------------------

def test_source_ref_pattern_rejects_invalid():
    """The source_ref pattern rejects values with spaces or leading dots."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    with pytest.raises(ValidationError):
        CameraRequest(camera_id="cam-1", source_ref="bad value")

    with pytest.raises(ValidationError):
        CameraRequest(camera_id="cam-1", source_ref=".leading-dot")


def test_source_ref_pattern_accepts_valid():
    """The source_ref pattern accepts valid opaque paths."""
    from ava.api.dto_events import CameraRequest

    for valid in ["secret-manager/vault/cam-1", "sm/refs/cam_1", "a.b:c/d-e"]:
        req = CameraRequest(camera_id="cam-1", source_ref=valid)
        assert req.source_ref == valid


# ---------------------------------------------------------------------------
# camera_patch stores 200 (not 201)
# ---------------------------------------------------------------------------

def test_camera_patch_stores_200():
    """camera_patch must store status 200."""
    txn = AsyncMock()
    txn.claim_key.return_value = (True, None)
    txn.read_target.return_value = TargetState(
        True, 3, '"etag"', {"camera_id": "cam-1", "site_id": "s1",
                            "deleted_at": None, "updated_at": "2026-01-01T00:00:00Z",
                            "display_name": "Front"}
    )
    txn.apply_mutation.return_value = TargetState(
        True, 4, '"etag2"', {"camera_id": "cam-1", "site_id": "s1",
                             "deleted_at": None, "updated_at": "2026-01-02T00:00:00Z",
                             "display_name": "Updated"}
    )

    async def run():
        return await execute_idempotent_mutation(
            txn=txn, namespace="caller", key_hash="key", fingerprint="fp",
            scope=MutationScope("camera:cam-1"), camera_id="cam-1",
            operation="camera_patch", params={"display_name": "Updated"},
        )

    result = asyncio.run(run())
    assert result.status_code == 200
    stored_status = txn.store_completed.call_args[0][1]
    assert stored_status == 200


# ---------------------------------------------------------------------------
# PATCH SQL parameter count matches placeholder count
# ---------------------------------------------------------------------------

def _make_mock_txn():
    """Create a mock _MutationTransaction that captures SQL/params."""
    from ava.persistence.mutation_postgres import _MutationTransaction

    txn = object.__new__(_MutationTransaction)
    txn._pool = None
    txn._operation = "camera_patch"
    txn._conn = None
    executed: list[tuple[str, tuple]] = []

    async def _capture(sql, params=()):
        executed.append((sql, params))

    txn._execute = _capture  # type: ignore[assignment]
    return txn, executed


def test_patch_sql_param_count_single_field():
    """A PATCH with one field must produce matching placeholders/params."""
    import asyncio as aio

    txn, executed = _make_mock_txn()

    async def run():
        await txn.apply_mutation(
            "cam-1", "camera_patch",
            {"site_id": None, "_fields_set": {"site_id"}},
        )

    # read_target will also be called at the end; stub it
    async def _stub_read(camera_id):
        from ava.application.mutation import TargetState
        return TargetState(True, 1, '"etag"', {"camera_id": camera_id})

    txn.read_target = _stub_read  # type: ignore[assignment]
    aio.run(run())
    sql, params = executed[0]
    set_part = sql.split("WHERE")[0]
    placeholder_count = set_part.count("%s")
    assert placeholder_count == 1, f"expected 1 SET placeholder, got {placeholder_count}"
    assert len(params) == 2, f"expected 2 params (field + camera_id), got {len(params)}"
    assert params[0] is None
    assert params[1] == "cam-1"


def test_patch_sql_param_count_all_fields():
    """A PATCH with all three fields must produce matching placeholders/params."""
    import asyncio as aio

    txn, executed = _make_mock_txn()

    async def run():
        await txn.apply_mutation(
            "cam-1", "camera_patch",
            {"site_id": "s2", "display_name": "New", "source_ref": "sm/vault/cam-1",
             "_fields_set": {"site_id", "display_name", "source_ref"}},
        )

    async def _stub_read(camera_id):
        from ava.application.mutation import TargetState
        return TargetState(True, 1, '"etag"', {"camera_id": camera_id})

    txn.read_target = _stub_read  # type: ignore[assignment]
    aio.run(run())
    sql, params = executed[0]
    set_part = sql.split("WHERE")[0]
    placeholder_count = set_part.count("%s")
    assert placeholder_count == 3, f"expected 3 SET placeholders, got {placeholder_count}"
    assert len(params) == 4, f"expected 4 params (3 fields + camera_id), got {len(params)}"


def test_patch_sql_param_count_no_fields():
    """A PATCH with zero explicit fields must produce safe SQL."""
    import asyncio as aio

    txn, executed = _make_mock_txn()

    async def run():
        await txn.apply_mutation(
            "cam-1", "camera_patch",
            {"site_id": None, "display_name": None, "source_ref": None,
             "_fields_set": set()},
        )

    async def _stub_read(camera_id):
        from ava.application.mutation import TargetState
        return TargetState(True, 1, '"etag"', {"camera_id": camera_id})

    txn.read_target = _stub_read  # type: ignore[assignment]
    aio.run(run())
    sql, params = executed[0]
    set_part = sql.split("WHERE")[0]
    placeholder_count = set_part.count("%s")
    assert placeholder_count == 0, f"expected 0 SET placeholders, got {placeholder_count}"
    assert len(params) == 1, f"expected 1 param (camera_id), got {len(params)}"


# ---------------------------------------------------------------------------
# PATCH fingerprint distinguishes different field sets
# ---------------------------------------------------------------------------

def test_patch_fingerprint_differs_for_different_field_sets():
    """{"site_id": null} and {"display_name": null} must produce different fingerprints."""
    from ava.application.mutation import compute_fingerprint

    # Simulate what the route does: model_dump() + _fields_set
    body_a = {"site_id": None, "display_name": None, "source_ref": None,
              "_fields_set": ["site_id"]}
    body_b = {"site_id": None, "display_name": None, "source_ref": None,
              "_fields_set": ["display_name"]}

    fp_a = compute_fingerprint("PATCH", "/api/v1/cameras/cam-1", body_a, '"etag"')
    fp_b = compute_fingerprint("PATCH", "/api/v1/cameras/cam-1", body_b, '"etag"')
    assert fp_a != fp_b, "fingerprints must differ when different fields are cleared"


def test_patch_fingerprint_same_for_identical_requests():
    """Identical PATCH requests (same fields, same values) produce the same fingerprint."""
    from ava.application.mutation import compute_fingerprint

    body = {"site_id": None, "display_name": None, "source_ref": None,
            "_fields_set": ["site_id"]}
    fp1 = compute_fingerprint("PATCH", "/api/v1/cameras/cam-1", body, '"etag"')
    fp2 = compute_fingerprint("PATCH", "/api/v1/cameras/cam-1", body, '"etag"')
    assert fp1 == fp2


# ---------------------------------------------------------------------------
# Camera ID whitespace rejection
# ---------------------------------------------------------------------------

def test_camera_id_rejects_whitespace():
    """Camera IDs with any whitespace must be rejected."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    for bad_id in ["cam 1", "cam\t1", "cam\n1", " cam-1", "cam-1 ", "  "]:
        with pytest.raises(ValidationError, match="whitespace"):
            CameraRequest(camera_id=bad_id)


def test_camera_id_accepts_valid():
    """Valid camera IDs (no whitespace, no '/') are accepted."""
    from ava.api.dto_events import CameraRequest

    for good_id in ["cam-1", "CAM_2", "a.b:c-d_e", "x" * 128]:
        req = CameraRequest(camera_id=good_id)
        assert req.camera_id == good_id


def test_camera_id_rejects_slash():
    """Camera IDs containing '/' are rejected (single-segment route addressing)."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    for bad_id in ["a/b", "/leading", "trailing/", "a//b"]:
        with pytest.raises(ValidationError, match="'/'"):
            CameraRequest(camera_id=bad_id)


def test_camera_id_rejects_empty():
    """Empty camera ID is rejected."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    with pytest.raises(ValidationError):
        CameraRequest(camera_id="")


def test_camera_id_rejects_too_long():
    """Camera IDs over 128 chars are rejected."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    with pytest.raises(ValidationError):
        CameraRequest(camera_id="x" * 129)


def test_camera_id_rejects_nul():
    """Camera IDs containing NUL are rejected (PostgreSQL text cannot store it)."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    with pytest.raises(ValidationError, match="NUL"):
        CameraRequest(camera_id="cam\x001")


def test_camera_id_rejects_dot_segments():
    """Camera IDs that are '.' or '..' are rejected (path-segment normalization)."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    for bad_id in [".", ".."]:
        with pytest.raises(ValidationError, match="must not be"):
            CameraRequest(camera_id=bad_id)


def test_camera_id_accepts_interior_dots():
    """Interior dots are permitted (e.g. 'cam.001', 'a.b:c-d_e')."""
    from ava.api.dto_events import CameraRequest

    for good_id in ["cam.001", "a.b.c", "x..y"]:
        req = CameraRequest(camera_id=good_id)
        assert req.camera_id == good_id


def test_camera_request_rejects_unknown_properties():
    """POST /cameras body with unknown fields returns 422."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CameraRequest(camera_id="cam-1", unknown_field="value")


def test_camera_patch_rejects_unknown_properties():
    """PATCH /cameras/{id} body with unknown fields returns 422."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraPatchRequest

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CameraPatchRequest(unknown_field="value")


def test_camera_request_rejects_nul_in_site_id():
    """POST /cameras: site_id containing NUL is rejected (PG text cannot store it)."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    with pytest.raises(ValidationError, match="site_id must not contain NUL"):
        CameraRequest(camera_id="cam-1", site_id="s\x00ite")


def test_camera_request_rejects_nul_in_display_name():
    """POST /cameras: display_name containing NUL is rejected."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraRequest

    with pytest.raises(ValidationError, match="display_name must not contain NUL"):
        CameraRequest(camera_id="cam-1", display_name="Front\x00Cam")


def test_camera_patch_rejects_nul_in_site_id():
    """PATCH /cameras/{id}: site_id containing NUL is rejected."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraPatchRequest

    with pytest.raises(ValidationError, match="site_id must not contain NUL"):
        CameraPatchRequest(site_id="s\x00ite")


def test_camera_patch_rejects_nul_in_display_name():
    """PATCH /cameras/{id}: display_name containing NUL is rejected."""
    from pydantic import ValidationError

    from ava.api.dto_events import CameraPatchRequest

    with pytest.raises(ValidationError, match="display_name must not contain NUL"):
        CameraPatchRequest(display_name="v\x002")


# ---------------------------------------------------------------------------
# Model-level ValueError returns 422 (not 500)
# ---------------------------------------------------------------------------

def test_model_level_value_error_returns_422():
    """A ValueError from model_post_init must return 422, not 500."""
    from unittest.mock import MagicMock

    from ava.api.app import AppConfig
    from ava.application.identity import CallerIdentity

    # Mock identity policy that accepts any token as admin
    class _TestPolicy:
        def verify(self, token: str) -> CallerIdentity:
            return CallerIdentity(
                subject="test", tenant="t1", roles=frozenset({"admin"}),
            )

    cfg = AppConfig(
        identity_policy=_TestPolicy(),  # type: ignore[arg-type]
        grant_repository=MagicMock(),
        event_repository=MagicMock(),
        camera_repository=MagicMock(),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        # Empty PATCH body triggers model_post_init ValueError
        response = client.patch(
            "/api/v1/cameras/cam-1",
            json={},
            headers={
                "If-Match": '"etag"',
                "Idempotency-Key": KEY,
                "Authorization": "Bearer admin-token",
            },
        )
    # Should be 422 (validation error), not 500
    assert response.status_code == 422, f"expected 422, got {response.status_code}: {response.text}"


def test_camera_id_whitespace_returns_422():
    """A camera ID with whitespace must return 422 via the validation handler."""
    from unittest.mock import MagicMock

    from ava.api.app import AppConfig
    from ava.application.identity import CallerIdentity

    class _TestPolicy:
        def verify(self, token: str) -> CallerIdentity:
            return CallerIdentity(
                subject="test", tenant="t1", roles=frozenset({"admin"}),
            )

    cfg = AppConfig(
        identity_policy=_TestPolicy(),  # type: ignore[arg-type]
        grant_repository=MagicMock(),
        event_repository=MagicMock(),
        camera_repository=MagicMock(),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/cameras",
            json={"camera_id": "bad id with spaces"},
            headers={
                "Idempotency-Key": KEY,
                "Authorization": "Bearer admin-token",
            },
        )
    # 422 validation error; redacted envelope never reflects the submitted value
    assert response.status_code == 422, f"expected 422, got {response.status_code}: {response.text}"
    assert "bad id with spaces" not in response.text
    assert response.json()["code"] == "validation_error"


def test_empty_site_id_post_rejected_without_mutation():
    """POST /cameras with site_id='' must be rejected at the DTO boundary.

    The PostgreSQL reader raises on empty non-null site_id, which would turn
    affected admin reads into 500 and make inventory skip the camera. Reject
    the write before it can persist; null and omitted site_id stay valid.
    """
    from ava.api.dto_events import CameraRequest

    with pytest.raises(ValueError):
        CameraRequest(camera_id="cam-1", site_id="")
    assert CameraRequest(camera_id="cam-1").site_id is None
    assert CameraRequest(camera_id="cam-1", site_id=None).site_id is None
    assert CameraRequest(camera_id="cam-1", site_id="site-1").site_id == "site-1"


def test_empty_site_id_patch_rejected_without_mutation():
    """PATCH /cameras/{id} with site_id='' must be rejected at the DTO boundary.

    Explicit null still clears the site; only empty non-null values are
    invalid.
    """
    from ava.api.dto_events import CameraPatchRequest

    with pytest.raises(ValueError):
        CameraPatchRequest(site_id="")
    assert CameraPatchRequest(site_id=None).site_id is None
    assert "site_id" in CameraPatchRequest(site_id=None).model_fields_set
    assert CameraPatchRequest(site_id="site-1").site_id == "site-1"


def test_empty_site_id_post_http_422_redacted():
    """HTTP POST with empty site_id returns the redacted 422 envelope."""
    from unittest.mock import MagicMock

    from ava.api.app import AppConfig
    from ava.application.identity import CallerIdentity

    class _TestPolicy:
        def verify(self, token: str) -> CallerIdentity:
            return CallerIdentity(subject="test", tenant="t1", roles=frozenset({"admin"}))

    cfg = AppConfig(
        identity_policy=_TestPolicy(),  # type: ignore[arg-type]
        grant_repository=MagicMock(),
        event_repository=MagicMock(),
        camera_repository=MagicMock(),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/cameras",
            json={"camera_id": "cam-1", "site_id": ""},
            headers={"Idempotency-Key": KEY, "Authorization": "Bearer admin-token"},
        )
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "validation_error"
    assert any(e["field"] == "site_id" for e in body["errors"])
    # No submitted value is reflected anywhere in the response.
    assert "" not in [e.get("message") for e in body["errors"]] or all(
        e["message"] == "Invalid value" for e in body["errors"]
    )


def test_empty_site_id_patch_http_422_redacted():
    """HTTP PATCH with empty site_id returns the redacted 422 envelope."""
    from unittest.mock import MagicMock

    from ava.api.app import AppConfig
    from ava.application.identity import CallerIdentity

    class _TestPolicy:
        def verify(self, token: str) -> CallerIdentity:
            return CallerIdentity(subject="test", tenant="t1", roles=frozenset({"admin"}))

    cfg = AppConfig(
        identity_policy=_TestPolicy(),  # type: ignore[arg-type]
        grant_repository=MagicMock(),
        event_repository=MagicMock(),
        camera_repository=MagicMock(),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        response = client.patch(
            "/api/v1/cameras/cam-1",
            json={"site_id": ""},
            headers={
                "Idempotency-Key": KEY,
                "Authorization": "Bearer admin-token",
                "If-Match": '"etag"',
            },
        )
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "validation_error"
    assert any(e["field"] == "site_id" for e in body["errors"])


def test_non_camera_validation_keeps_standard_422():
    """Validation errors on non-camera routes keep the framework's 422 shape.

    The redacted problem+json envelope is limited to the two camera write
    routes; other endpoints must not change their existing error contract.
    """
    from unittest.mock import MagicMock

    from ava.api.app import AppConfig
    from ava.application.identity import CallerIdentity

    class _TestPolicy:
        def verify(self, token: str) -> CallerIdentity:
            return CallerIdentity(subject="test", tenant="t1", roles=frozenset({"admin"}))

    cfg = AppConfig(
        identity_policy=_TestPolicy(),  # type: ignore[arg-type]
        grant_repository=MagicMock(),
        event_repository=MagicMock(),
        camera_repository=MagicMock(),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/events",
            params={"limit": "not-a-number"},
            headers={"Idempotency-Key": KEY, "Authorization": "Bearer admin-token"},
        )
    assert response.status_code == 422
    # Standard FastAPI validation envelope: detail is a list of error dicts.
    body = response.json()
    assert "detail" in body
    assert isinstance(body["detail"], list)
    assert body["detail"]
    first = body["detail"][0]
    assert "loc" in first and "msg" in first and "type" in first


@pytest.mark.parametrize("schema_name", ["CameraRequest", "CameraPatchRequest"])
@pytest.mark.parametrize("field", ["site_id", "display_name"])
@pytest.mark.parametrize("value,valid", [("valid", True), (None, True), ("bad\x00value", False)])
def test_camera_write_schema_rejects_nul(schema_name, field, value, valid):
    from jsonschema import Draft202012Validator

    from ava.api.schema import load_schema

    schema = load_schema()["components"]["schemas"][schema_name]
    body = {field: value}
    if schema_name == "CameraRequest":
        body["camera_id"] = "camera-1"
    assert Draft202012Validator(schema).is_valid(body) is valid
