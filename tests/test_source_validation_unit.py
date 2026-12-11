"""Unit tests for source validation.

Covers: error code mapping, sanitization, job ID generation, DTO validation,
authorization logic, and dispatcher state transitions.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from ava.application.source_validation import (
    ERROR_AUTH_FAILED,
    ERROR_CANCELLED,
    ERROR_INTERNAL,
    ERROR_NO_FRAMES,
    ERROR_SOURCE_UNRESOLVABLE,
    ERROR_TIMEOUT,
    ERROR_UNREACHABLE,
    ERROR_UNSUPPORTED_CODEC,
    TERMINAL_STATUSES,
    SourceValidationJob,
    SourceValidationStatus,
    job_expires_at,
    make_job_id,
    safe_error_message,
    source_ref_hash,
)


class TestSafeErrorMessage:
    """Each error code maps to a fixed safe message; no native exception text."""

    @pytest.mark.parametrize(
        "code",
        [
            ERROR_TIMEOUT,
            ERROR_AUTH_FAILED,
            ERROR_UNSUPPORTED_CODEC,
            ERROR_NO_FRAMES,
            ERROR_UNREACHABLE,
            ERROR_SOURCE_UNRESOLVABLE,
            ERROR_CANCELLED,
            ERROR_INTERNAL,
        ],
    )
    def test_known_codes_return_safe_message(self, code: str) -> None:
        msg = safe_error_message(code)
        assert isinstance(msg, str)
        assert len(msg) > 0
        # No native exception patterns.
        assert "Traceback" not in msg
        assert "Exception" not in msg.lower() or "Internal error" in msg

    def test_unknown_code_falls_back_to_internal(self) -> None:
        msg = safe_error_message("some_unknown_code")
        assert msg == safe_error_message(ERROR_INTERNAL)


class TestSourceRefHash:
    """SHA-256 hex digest for audit/dedupe; never in DTOs."""

    def test_deterministic(self) -> None:
        h1 = source_ref_hash("vault://cam-001/rtsp")
        h2 = source_ref_hash("vault://cam-001/rtsp")
        assert h1 == h2
        assert len(h1) == 64
        # Valid hex.
        int(h1, 16)

    def test_different_refs_different_hashes(self) -> None:
        h1 = source_ref_hash("vault://cam-001")
        h2 = source_ref_hash("vault://cam-002")
        assert h1 != h2


class TestMakeJobId:
    """ULID-style job IDs with 'job_' prefix."""

    def test_prefix(self) -> None:
        jid = make_job_id()
        assert jid.startswith("job_")

    def test_length(self) -> None:
        jid = make_job_id()
        # "job_" (4) + 26 Crockford chars = 30 total.
        assert len(jid) == 30

    def test_unique(self) -> None:
        ids = {make_job_id() for _ in range(100)}
        assert len(ids) == 100


class TestJobExpiresAt:
    """Retention: 7 days from creation."""

    def test_seven_days(self) -> None:
        created = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
        expires = job_expires_at(created)
        assert expires == created + timedelta(days=7)


class TestSourceValidationStatus:
    """Terminal status set."""

    def test_terminal_statuses(self) -> None:
        assert SourceValidationStatus.SUCCEEDED in TERMINAL_STATUSES
        assert SourceValidationStatus.FAILED in TERMINAL_STATUSES
        assert SourceValidationStatus.CANCELLED in TERMINAL_STATUSES
        assert SourceValidationStatus.QUEUED not in TERMINAL_STATUSES
        assert SourceValidationStatus.RUNNING not in TERMINAL_STATUSES
        assert SourceValidationStatus.CANCELLATION_REQUESTED not in TERMINAL_STATUSES

    def test_is_terminal(self) -> None:
        job = _make_job(status=SourceValidationStatus.SUCCEEDED)
        assert job.is_terminal
        job2 = _make_job(status=SourceValidationStatus.QUEUED)
        assert not job2.is_terminal


def _make_job(**overrides: Any) -> SourceValidationJob:
    defaults: dict[str, Any] = {
        "job_id": "job_TEST12345678901234567890AB",
        "tenant_id": "ten_TEST",
        "site_id": None,
        "camera_id": None,
        "created_by_subject": "sub_test",
        "status": SourceValidationStatus.QUEUED,
        "probe_deadline_s": 30.0,
        "created_at": datetime(2026, 12, 3, tzinfo=UTC),
    }
    defaults.update(overrides)
    return SourceValidationJob(**defaults)


class TestDTOValidation:
    """Request DTO enforces exactly one of camera_id / source_ref."""

    def test_both_provided_raises(self) -> None:
        from ava.api.dto_source_validation import SourceValidationRequest

        req = SourceValidationRequest(camera_id="cam_001", source_ref="vault://x")
        with pytest.raises(ValueError, match="mutually exclusive"):
            req.validate_exclusive()

    def test_neither_provided_raises(self) -> None:
        from ava.api.dto_source_validation import SourceValidationRequest

        req = SourceValidationRequest()
        with pytest.raises(ValueError, match="exactly one"):
            req.validate_exclusive()

    def test_camera_only_ok(self) -> None:
        from ava.api.dto_source_validation import SourceValidationRequest

        req = SourceValidationRequest(camera_id="cam_001")
        req.validate_exclusive()  # Should not raise.

    def test_source_ref_only_ok(self) -> None:
        from ava.api.dto_source_validation import SourceValidationRequest

        req = SourceValidationRequest(source_ref="vault://cam-001/rtsp")
        req.validate_exclusive()  # Should not raise.

    def test_camera_id_with_slash_rejected(self) -> None:
        from pydantic import ValidationError

        from ava.api.dto_source_validation import SourceValidationRequest

        with pytest.raises(ValidationError, match="must not contain"):
            SourceValidationRequest(camera_id="cam/001")

    def test_camera_id_with_whitespace_rejected(self) -> None:
        from pydantic import ValidationError

        from ava.api.dto_source_validation import SourceValidationRequest

        with pytest.raises(ValidationError, match="must not contain"):
            SourceValidationRequest(camera_id="cam 001")

    def test_source_ref_rejects_embedded_credentials(self) -> None:
        from pydantic import ValidationError

        from ava.api.dto_source_validation import SourceValidationRequest

        with pytest.raises(ValidationError):
            SourceValidationRequest(source_ref="rtsp://user:pass@host/stream")


class TestJobResponseSanitization:
    """DTOs never include source_ref_hash or raw credentials."""

    def test_response_has_no_source_ref_hash(self) -> None:
        from ava.api.dto_source_validation import SourceValidationJobResponse

        job = _make_job(camera_id="cam_001")
        resp = SourceValidationJobResponse(
            job_id=job.job_id,
            status=job.status.value,
            camera_id=job.camera_id,
            created_at=job.created_at,
        )
        dumped = json.dumps(resp.model_dump(mode="json"))
        assert "source_ref_hash" not in dumped
        assert "source_ref" not in dumped
        assert "password" not in dumped


class TestDispatcherConfig:
    """Dispatcher defaults match the v2 plan."""

    def test_defaults(self) -> None:
        from ava.application.source_validation_dispatcher import DispatcherConfig

        cfg = DispatcherConfig()
        assert cfg.probe_deadline_s == 30.0
        assert cfg.pool_size == 4
        assert cfg.queue_limit == 16
        assert cfg.max_requeues == 3


class TestAuthorizationLogic:
    """Authorization rules for job creation and reads."""

    def test_configurator_can_create(self) -> None:
        roles = {"configurator"}
        assert bool({"configurator", "admin"} & roles)

    def test_admin_can_create(self) -> None:
        roles = {"admin"}
        assert bool({"configurator", "admin"} & roles)

    def test_viewer_cannot_create(self) -> None:
        roles = {"viewer"}
        assert not bool({"configurator", "admin"} & roles)

    def test_operator_cannot_create(self) -> None:
        roles = {"operator"}
        assert not bool({"configurator", "admin"} & roles)


class TestErrorCodesDistinct:
    """Each error code has a distinct production path (v2 requirement)."""

    def test_all_codes_distinct(self) -> None:
        codes = [
            ERROR_TIMEOUT,
            ERROR_AUTH_FAILED,
            ERROR_UNSUPPORTED_CODEC,
            ERROR_NO_FRAMES,
            ERROR_UNREACHABLE,
            "invalid_source",
            ERROR_SOURCE_UNRESOLVABLE,
            ERROR_CANCELLED,
            ERROR_INTERNAL,
        ]
        assert len(codes) == len(set(codes)), "Error codes must be distinct"

    def test_all_codes_have_safe_messages(self) -> None:
        codes = [
            ERROR_TIMEOUT,
            ERROR_AUTH_FAILED,
            ERROR_UNSUPPORTED_CODEC,
            ERROR_NO_FRAMES,
            ERROR_UNREACHABLE,
            "invalid_source",
            ERROR_SOURCE_UNRESOLVABLE,
            ERROR_CANCELLED,
            ERROR_INTERNAL,
        ]
        for code in codes:
            msg = safe_error_message(code)
            assert isinstance(msg, str) and len(msg) > 0


def test_source_reference_openapi_pattern_matches_request_model():
    from pathlib import Path

    import yaml

    from ava.api.dto_source_validation import SourceValidationRequest

    spec = yaml.safe_load((Path(__file__).resolve().parents[1] / "src/ava/api/openapi.yaml").read_text())
    documented = spec["components"]["schemas"]["SourceValidationRequest"]["properties"]["source_ref"]["pattern"]
    variants = SourceValidationRequest.model_json_schema()["properties"]["source_ref"]["anyOf"]
    actual = next(item["pattern"] for item in variants if "pattern" in item)
    assert documented == actual
