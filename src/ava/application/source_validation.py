"""Source validation job types and ports."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Protocol


class SourceValidationStatus(str, Enum):
    """Lifecycle states for a source validation job."""

    QUEUED = "queued"
    RUNNING = "running"
    CANCELLATION_REQUESTED = "cancellation_requested"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES: frozenset[SourceValidationStatus] = frozenset(
    {
        SourceValidationStatus.SUCCEEDED,
        SourceValidationStatus.FAILED,
        SourceValidationStatus.CANCELLED,
    }
)

# Error codes shared by source validation adapters.
ERROR_TIMEOUT = "timeout"
ERROR_AUTH_FAILED = "auth_failed"
ERROR_UNSUPPORTED_CODEC = "unsupported_codec"
ERROR_NO_FRAMES = "no_frames"
ERROR_UNREACHABLE = "unreachable"
ERROR_INVALID_SOURCE = "invalid_source"
ERROR_SOURCE_UNRESOLVABLE = "source_unresolvable"
ERROR_CANCELLED = "cancelled"
ERROR_INTERNAL = "internal"

# Fixed safe messages per error code (v2 sanitization: no native exception text).
_ERROR_MESSAGES: dict[str, str] = {
    ERROR_TIMEOUT: "Source probe exceeded the deadline.",
    ERROR_AUTH_FAILED: "Source rejected authentication.",
    ERROR_UNSUPPORTED_CODEC: "Source uses an unsupported codec or container.",
    ERROR_NO_FRAMES: "Source opened but delivered no frames within the deadline.",
    ERROR_UNREACHABLE: "Source could not be reached.",
    ERROR_INVALID_SOURCE: "Source reference is invalid or missing.",
    ERROR_SOURCE_UNRESOLVABLE: "Stored source reference could not be resolved after restart.",
    ERROR_CANCELLED: "Validation was cancelled by the caller.",
    ERROR_INTERNAL: "Internal error during validation.",
}


def safe_error_message(error_code: str) -> str:
    """Return the fixed safe message for *error_code*; never native exception text."""
    return _ERROR_MESSAGES.get(error_code, _ERROR_MESSAGES[ERROR_INTERNAL])


@dataclass(frozen=True)
class SourceValidationJob:
    """A single source validation job row."""

    job_id: str
    tenant_id: str
    site_id: str | None
    camera_id: str | None
    created_by_subject: str
    status: SourceValidationStatus
    probe_deadline_s: float
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    expires_at: datetime | None = None
    result: dict[str, Any] | None = None
    error_code: str | None = None
    error_detail: str | None = None
    requeue_count: int = 0
    claim_token: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


@dataclass(frozen=True)
class SourceValidationResult:
    """Probe outcome returned by the prober."""

    ok: bool
    width: int = 0
    height: int = 0
    fps: float = 0.0
    error_code: str | None = None


@dataclass(frozen=True)
class SourceCredential:
    """Opaque resolved credential for a source reference (ADR-16)."""

    url: str
    username: str | None = None
    password: str | None = None


class SourceCredentialResolver(Protocol):
    """Resolves opaque source references to live credentials.

    The application layer never handles raw credentials; this port is the
    only boundary where a secret-manager reference becomes a usable URL.
    """

    def resolve(self, source_ref: str) -> SourceCredential | None: ...


class SourceProber(Protocol):
    """Probes a live source and returns a bounded result."""

    def probe(self, credential: SourceCredential, deadline_s: float) -> SourceValidationResult: ...


def source_ref_hash(source_ref: str) -> str:
    """SHA-256 hex digest of a source reference (audit/dedupe only; never in DTOs)."""
    return hashlib.sha256(source_ref.encode("utf-8")).hexdigest()


def make_job_id() -> str:
    """Generate a ULID-style job ID prefixed with 'job_'."""
    import os
    import time

    ts = int(time.time())
    rand = os.urandom(10)
    # Crockford base32 encoding (simplified; 26 chars total after prefix)
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    n = (ts << 80) | int.from_bytes(rand, "big")
    chars = []
    for _ in range(26):
        chars.append(alphabet[n % 32])
        n //= 32
    return "job_" + "".join(reversed(chars))


# Retention: jobs expire 7 days after creation.
RETENTION_DAYS = 7


def job_expires_at(created_at: datetime) -> datetime:
    return created_at + timedelta(days=RETENTION_DAYS)
