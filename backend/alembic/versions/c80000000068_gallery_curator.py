"""Add user roles and gallery curator favorite/soft-delete audit fields."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000068"
down_revision = "c80000000067"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '10s'")

    op.add_column(
        "users",
        sa.Column("role", sa.String(16), nullable=False, server_default="admin"),
    )
    op.add_column(
        "gallery_images",
        sa.Column("is_favorite", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "gallery_images",
        sa.Column("favorited_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "gallery_images",
        sa.Column("favorited_by", sa.String(64), nullable=True),
    )
    op.add_column(
        "gallery_images",
        sa.Column("deleted_by", sa.String(64), nullable=True),
    )
    op.create_index(
        "ix_gallery_images_favorite_keyword",
        "gallery_images",
        ["keyword"],
        postgresql_where=sa.text("is_favorite"),
        if_not_exists=True,
    )


def downgrade():
    op.drop_index("ix_gallery_images_favorite_keyword", table_name="gallery_images")
    op.drop_column("gallery_images", "deleted_by")
    op.drop_column("gallery_images", "favorited_by")
    op.drop_column("gallery_images", "favorited_at")
    op.drop_column("gallery_images", "is_favorite")
    op.drop_column("users", "role")
