"""Camera registry write path: display_name and source_ref columns.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-25

Adds ``display_name`` (optional human-readable label) and ``source_ref``
(secret-manager reference, write-only) to the cameras table. Both columns
are nullable; existing rows are backfilled with NULL.

``source_ref`` is a secret-manager path (e.g. ``secret-manager:cam/cam-001/rtsp``),
never a raw credential. It is accepted on input and never returned in API
responses or error bodies.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "cameras",
        sa.Column("display_name", sa.Text(), nullable=True),
    )
    op.add_column(
        "cameras",
        sa.Column("source_ref", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("cameras", "source_ref")
    op.drop_column("cameras", "display_name")
