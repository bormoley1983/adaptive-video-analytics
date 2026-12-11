"""DTOs for source validation endpoints."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class SourceValidationRequest(BaseModel):
    """Request body for POST /source-validations."""

    model_config = {"extra": "forbid"}

    camera_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Camera ID for stored-source jobs (must have a source_ref).",
    )
    source_ref: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/\-]{0,255}$",
        description="Opaque secret-manager reference for proposed-source jobs.",
    )

    @field_validator("camera_id")
    @classmethod
    def _validate_camera_id(cls, v: str | None) -> str | None:
        if v is not None and "/" in v:
            raise ValueError("camera_id must not contain '/'")
        if v is not None and any(c.isspace() for c in v):
            raise ValueError("camera_id must not contain whitespace")
        return v

    def validate_exclusive(self) -> None:
        """Exactly one of camera_id or source_ref must be provided."""
        if self.camera_id is None and self.source_ref is None:
            raise ValueError("exactly one of camera_id or source_ref is required")
        if self.camera_id is not None and self.source_ref is not None:
            raise ValueError("camera_id and source_ref are mutually exclusive")


class SourceValidationJobResponse(BaseModel):
    """Response for a source validation job (GET and POST 202)."""

    model_config = {"extra": "forbid"}

    job_id: str
    status: Literal[
        "queued",
        "running",
        "cancellation_requested",
        "succeeded",
        "failed",
        "cancelled",
    ]
    camera_id: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: dict[str, Any] | None = Field(
        default=None,
        description="Probe result (width, height, fps) when succeeded.",
    )
    error_code: str | None = Field(
        default=None,
        description=(
            "Machine-readable failure code: timeout, auth_failed, "
            "unsupported_codec, no_frames, unreachable, invalid_source, "
            "source_unresolvable, cancelled, internal."
        ),
    )
    error_detail: str | None = Field(
        default=None,
        description="Fixed safe message (no secrets, paths, or native exception text).",
    )
