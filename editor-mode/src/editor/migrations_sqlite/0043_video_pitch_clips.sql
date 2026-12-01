-- Alembic revision 0055: what the video will show, its clips kept for another voice.
ALTER TABLE editor.videos ADD COLUMN pitch text;
ALTER TABLE editor.videos ADD COLUMN clips blob;
ALTER TABLE editor.videos ADD COLUMN clips_of integer;
