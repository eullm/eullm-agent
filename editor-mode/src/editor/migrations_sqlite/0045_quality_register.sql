-- Alembic revision 0057: the register of the newsroom's work, the updates suggested for
-- articles online, the monthly report and the diary prepared from each release.
CREATE TABLE editor.quality_events (
    id integer PRIMARY KEY AUTOINCREMENT,
    tenant_id text NOT NULL REFERENCES tenants,
    site_id integer REFERENCES sites ON DELETE CASCADE,
    at text NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f000', 'now')),
    kind text NOT NULL,
    key text NOT NULL,
    reason text,
    ref text NOT NULL DEFAULT '{}',
    version text
);
CREATE UNIQUE INDEX editor.quality_events_once ON quality_events (tenant_id, coalesce(site_id, 0), kind, key);
CREATE INDEX editor.quality_events_day ON quality_events (tenant_id, site_id, at);
CREATE TABLE editor.quality_daily (
    tenant_id text NOT NULL REFERENCES tenants,
    site_id integer NOT NULL REFERENCES sites ON DELETE CASCADE,
    day text NOT NULL,
    metric text NOT NULL,
    value integer NOT NULL,
    detail text,
    version text,
    PRIMARY KEY (tenant_id, site_id, day, metric)
);
CREATE TABLE editor.update_suggestions (
    id integer PRIMARY KEY AUTOINCREMENT,
    tenant_id text NOT NULL REFERENCES tenants,
    site_id integer NOT NULL REFERENCES sites ON DELETE CASCADE,
    draft_id integer NOT NULL REFERENCES drafts ON DELETE CASCADE,
    proposal_id integer NOT NULL REFERENCES proposals ON DELETE CASCADE,
    items text NOT NULL DEFAULT '[]',
    fact text NOT NULL,
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'writing', 'done', 'dismissed')),
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f000', 'now')),
    decided_at text,
    decided_by text
);
CREATE INDEX editor.update_suggestions_site ON update_suggestions (tenant_id, site_id, status, created_at);
-- SQLite cannot drop a UNIQUE constraint: the table is made again.
CREATE TABLE editor.weekly_reports_new (
    id integer PRIMARY KEY AUTOINCREMENT,
    tenant_id text NOT NULL REFERENCES tenants,
    week_start text NOT NULL,
    body_md text NOT NULL,
    body_html text NOT NULL,
    sent_to text,
    sent_at text,
    send_error text,
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f000', 'now')),
    period text NOT NULL DEFAULT 'week',
    UNIQUE (tenant_id, period, week_start)
);
INSERT INTO editor.weekly_reports_new (id, tenant_id, week_start, body_md, body_html, sent_to, sent_at, send_error, created_at)
    SELECT id, tenant_id, week_start, body_md, body_html, sent_to, sent_at, send_error, created_at FROM editor.weekly_reports;
DROP TABLE editor.weekly_reports;
ALTER TABLE editor.weekly_reports_new RENAME TO weekly_reports;
CREATE TABLE editor.diary_entries (
    id integer PRIMARY KEY AUTOINCREMENT,
    slug text NOT NULL UNIQUE,
    version text,
    state text NOT NULL CHECK (state IN ('draft', 'approved', 'published', 'discarded', 'skipped')),
    entry text NOT NULL DEFAULT '{}',
    channels text NOT NULL DEFAULT '{}',
    note text,
    error text,
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f000', 'now')),
    updated_at text NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f000', 'now')),
    decided_by text,
    published_at text
);
