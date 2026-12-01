-- Alembic revision 0056: the month's videos of a plan become seconds (30 a video).
ALTER TABLE editor.plans RENAME COLUMN max_videos_month TO max_video_seconds_month;
UPDATE editor.plans SET max_video_seconds_month = max_video_seconds_month * 30 WHERE max_video_seconds_month IS NOT NULL;
ALTER TABLE editor.tenants RENAME COLUMN max_videos_month TO max_video_seconds_month;
UPDATE editor.tenants SET max_video_seconds_month = max_video_seconds_month * 30 WHERE max_video_seconds_month IS NOT NULL;
