"""Add yt_clip_enhance on target_fanpages and media_library_items table."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000062"
down_revision = "c80000000061"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.add_column("target_fanpages", sa.Column("yt_clip_enhance", sa.JSON(), nullable=True))
    op.create_table(
        "media_library_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("file_path", sa.String(512), nullable=False),
        sa.Column("url", sa.String(512), nullable=False),
        sa.Column("duration_s", sa.Float(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_media_library_items_kind", "media_library_items", ["kind"])


def downgrade():
    op.drop_index("ix_media_library_items_kind", table_name="media_library_items")
    op.drop_table("media_library_items")
    op.drop_column("target_fanpages", "yt_clip_enhance")
