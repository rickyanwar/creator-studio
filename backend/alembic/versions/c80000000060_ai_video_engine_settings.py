"""Per-brand AI engine settings and video clip QC engine audit."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000060"
down_revision = "c80000000059"
branch_labels = None
depends_on = None


def upgrade():
    # New tables only, no foreign keys: never wait long on a lock held by a busy worker.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET lock_timeout = '15s'")
    op.create_table(
        "ai_video_engine_settings",
        sa.Column("fanpage_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("check_engine", sa.String(16), nullable=False, server_default="antigravity"),
        sa.Column("prompt_engine", sa.String(16), nullable=False, server_default="chatgpt_codex"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "video_clip_qc_engines",
        sa.Column("qc_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("check_engine", sa.String(16), nullable=True),
        sa.Column("prompt_engine", sa.String(16), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def downgrade():
    op.drop_table("video_clip_qc_engines")
    op.drop_table("ai_video_engine_settings")
