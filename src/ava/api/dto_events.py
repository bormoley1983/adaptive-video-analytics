"""Wire-format DTOs for the S5 read endpoints (events, cameras, grants).

Neutral by design (decision D3): no local paths, RTSP URLs, tenant fields on
events or persistence internals. Ownership is expressed by access — the same
camera and its history render identically for every granted tenant.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, ValidationInfo, field_validator


def _validate_camera_id(v: str) -> str:
    """Camera IDs must be non-empty, at most 128 chars, no whitespace, '/', or control chars.

    Rejects '.', '..', and any ID containing NUL (PostgreSQL text cannot
    store it). Dots are permitted as interior characters (e.g. "cam.001")
    but not as the entire value (path-segment normalization risk).
    """
    if not v or len(v) > 128:
        raise ValueError("camera_id must be 1-128 characters")
    if any(c.isspace() for c in v):
        raise ValueError("camera_id must not contain whitespace")
    if "/" in v:
        raise ValueError("camera_id must not contain '/'")
    if "\x00" in v:
        raise ValueError("camera_id must not contain NUL")
    if v in (".", ".."):
        raise ValueError("camera_id must not be '.' or '..'")
    return v


def _validate_no_nul(v: str | None, field: str) -> str | None:
    """Reject NUL bytes in persisted text fields (PostgreSQL text cannot store them)."""
    if v is not None and "\x00" in v:
        raise ValueError(f"{field} must not contain NUL")
    return v


class EventEvidence(BaseModel):
    """Sanitized evidence metadata; paths never leave the API."""

    kind: str | None = None  # "snapshot" | "clip" | null


class EventItem(BaseModel):
    """One event in a list response (D3 neutral shape)."""

    schema_version: str
    event_id: str
    camera_id: str
    session_id: str
    track_id: int
    rule_id: str
    rule_type: str
    class_label: str
    confidence: float
    source_time_s: float
    emitted_utc: str
    config_version: str
    capture_utc: str | None = None
    time_basis: str | None = None
    evidence: EventEvidence | None = None


class EventsPageResponse(BaseModel):
    """GET /api/v1/events response (cursor pagination, D6)."""

    items: list[EventItem]
    next_cursor: str | None = None


class EventDetailResponse(EventItem):
    """GET /api/v1/events/{event_id} response — same neutral shape."""


class CameraItem(BaseModel):
    """One camera in the inventory response (D3/D4)."""

    camera_id: str
    site_id: str | None = None
    display_name: str | None = None


class CamerasResponse(BaseModel):
    """GET /api/v1/cameras response."""

    cameras: list[CameraItem]


class GrantRequest(BaseModel):
    """PUT /api/v1/grants/{camera_id} body (admin-only)."""

    site_id: str | None = None
    tenant_ids: list[str] = Field(min_length=1)


class GrantResponse(BaseModel):
    """Current trusted assignment for a camera."""

    camera_id: str
    site_id: str | None = None
    tenant_ids: list[str] = []
    updated_at: str | None = None


class CameraState(BaseModel):
    """GET /api/v1/cameras/{camera_id} response (admin, F-1-S6).

    Exposes the full camera row including ``deleted_at`` so operators can
    inspect soft-deleted cameras. Grants are independently revocable via
    hard delete; this endpoint reflects camera state only.

    ``display_name`` is an optional human-readable label (F-2-S1).
    ``source_ref`` is write-only and never appears in responses.
    """

    camera_id: str
    site_id: str | None = None
    deleted_at: str | None = None
    updated_at: str | None = None
    display_name: str | None = None


_SOURCE_REF_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._:/\-]{0,255}$"


class CameraRequest(BaseModel):
    """POST /api/v1/cameras body (admin-only, F-2-S1).

    Creates a new camera or reactivates a soft-deleted one. ``source_ref``
    is a secret-manager reference (write-only); it must match the opaque
    path pattern and is never returned in responses. Unknown properties
    are rejected.
    """

    model_config = {"extra": "forbid"}

    camera_id: str = Field(min_length=1, max_length=128)
    site_id: str | None = Field(default=None, min_length=1)
    display_name: str | None = None
    source_ref: str | None = Field(default=None, pattern=_SOURCE_REF_PATTERN)

    @field_validator("camera_id")
    @classmethod
    def _check_camera_id(cls, v: str) -> str:
        return _validate_camera_id(v)

    @field_validator("site_id", "display_name")
    @classmethod
    def _check_no_nul(cls, v: str | None, info: ValidationInfo) -> str | None:
        return _validate_no_nul(v, info.field_name)


class CameraPatchRequest(BaseModel):
    """PATCH /api/v1/cameras/{camera_id} body (admin-only, F-2-S1).

    Partial update: omitted fields keep their current value; explicit null
    clears the field. At least one field must be present (explicit null
    counts as present). Unknown properties are rejected. ``source_ref`` is
    write-only and never returned in responses.
    """

    model_config = {"extra": "forbid"}

    site_id: str | None = Field(default=None, min_length=1)
    display_name: str | None = None
    source_ref: str | None = Field(default=None, pattern=_SOURCE_REF_PATTERN)

    @field_validator("site_id", "display_name")
    @classmethod
    def _check_no_nul(cls, v: str | None, info: ValidationInfo) -> str | None:
        return _validate_no_nul(v, info.field_name)

    def model_post_init(self, __context: object, /) -> None:
        # Distinguish omitted (not in input) from explicit null (in input,
        # value None). Pydantic v2 tracks which fields were actually present.
        if not self.model_fields_set:
            raise ValueError("at least one of site_id, display_name, source_ref must be provided")
