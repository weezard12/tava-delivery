"""Store product image bytes locally.

Revision ID: 0003
Revises: 0002
"""

from alembic import op
from sqlalchemy import Column, LargeBinary, String, text

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", Column("image_type", String(25), nullable=True))
    op.add_column("products", Column("image_data", LargeBinary(), nullable=True))
    # Revisit every legacy entry, including ones previously recorded without a URL.
    op.execute(text("UPDATE products SET fetched_at = NULL"))


def downgrade() -> None:
    with op.batch_alter_table("products") as batch_op:
        batch_op.drop_column("image_data")
        batch_op.drop_column("image_type")
