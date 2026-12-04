"""Retry misses recorded by the previous image downloader.

Revision ID: 0004
Revises: 0003
"""

from alembic import op
from sqlalchemy import text

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(text("UPDATE products SET fetched_at = NULL WHERE image_type IS NULL"))


def downgrade() -> None:
    pass  # Negative cache timestamps are disposable.
