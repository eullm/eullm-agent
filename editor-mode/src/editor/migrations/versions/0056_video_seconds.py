"""plans/tenants.max_videos_month becomes max_video_seconds_month (Francesco,
2026-12-01: "dobbiamo rendere quel video al mese in secondi/mese"): every
video uses its own length of the month's quota, so a 60-second video counts
twice a 30-second one. The numbers become seconds at 30 seconds a video.
NULL keeps its meaning (no number: unlimited only for a newsroom without a
customer, see videos.allowance).

Revision ID: 0056
Revises: 0055
"""

from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None

PER_VIDEO = 30


def upgrade() -> None:
    for table in ("plans", "tenants"):
        # A database whose code already read the new column before this revision (tests) has both.
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'editor'
                           AND table_name = '{table}' AND column_name = 'max_video_seconds_month') THEN
                    UPDATE editor.{table} SET max_video_seconds_month = max_videos_month * {PER_VIDEO}
                        WHERE max_videos_month IS NOT NULL;
                    ALTER TABLE editor.{table} DROP COLUMN max_videos_month;
                ELSE
                    ALTER TABLE editor.{table} RENAME COLUMN max_videos_month TO max_video_seconds_month;
                    UPDATE editor.{table} SET max_video_seconds_month = max_video_seconds_month * {PER_VIDEO}
                        WHERE max_video_seconds_month IS NOT NULL;
                END IF;
            END $$;
        """)


def downgrade() -> None:
    for table in ("plans", "tenants"):
        op.execute(f"UPDATE editor.{table} SET max_video_seconds_month = max_video_seconds_month / {PER_VIDEO} "
                   "WHERE max_video_seconds_month IS NOT NULL")
        op.execute(f"ALTER TABLE editor.{table} RENAME COLUMN max_video_seconds_month TO max_videos_month")
