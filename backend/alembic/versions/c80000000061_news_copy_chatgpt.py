"""Add isolated secondary ChatGPT settings for the Mode 2 copywriter."""

from alembic import op
import sqlalchemy as sa

revision = "c80000000061"
down_revision = "c80000000060"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("settings", sa.Column(
        "news_copy_chatgpt_enabled", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.add_column("settings", sa.Column(
        "news_copy_chatgpt_base_url", sa.String(256), nullable=False,
        server_default="http://172.17.0.1:8101",
    ))
    op.add_column("settings", sa.Column("news_copy_chatgpt_token_encrypted", sa.String(512)))
    op.add_column("settings", sa.Column(
        "news_copy_chatgpt_profile", sa.String(64), nullable=False, server_default="kedua",
    ))


def downgrade():
    op.drop_column("settings", "news_copy_chatgpt_profile")
    op.drop_column("settings", "news_copy_chatgpt_token_encrypted")
    op.drop_column("settings", "news_copy_chatgpt_base_url")
    op.drop_column("settings", "news_copy_chatgpt_enabled")
