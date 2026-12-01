"""videos.pitch: what the video will show, said to the newsroom deciding
whether to make it; videos.clips: the clips of a video in scenes, kept with
the video so it can be made again with the voice in another language;
videos.clips_of: the video whose clips a new language reuses.

Revision ID: 0055
Revises: 0054
"""

from alembic import op

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE editor.videos ADD COLUMN IF NOT EXISTS pitch text")
    op.execute("ALTER TABLE editor.videos ADD COLUMN IF NOT EXISTS clips bytea")
    op.execute("ALTER TABLE editor.videos ADD COLUMN IF NOT EXISTS clips_of bigint")


def downgrade() -> None:
    op.execute("ALTER TABLE editor.videos DROP COLUMN clips_of")
    op.execute("ALTER TABLE editor.videos DROP COLUMN clips")
    op.execute("ALTER TABLE editor.videos DROP COLUMN pitch")
