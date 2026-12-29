"""The register of the newsroom's work (Francesco 2026-12-28, quality.py),
the updates suggested for articles online (refresh.py), the monthly report
and the diary prepared from each release (diary.py):
- quality_events: the facts no other table keeps, each once (the unique
  index: a retry or a second round adds nothing);
- quality_daily: each day's totals by site and metric, kept for good;
- update_suggestions: an article online and the new fact that touches it;
- weekly_reports.period: 'week' or 'month', in the same table;
- diary_entries: the operator's, no newsroom's: owner connection only.

Revision ID: 0057
Revises: 0056
"""

from alembic import op

from editor.migrations.rls import APP_ROLE, tenant_rls

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE editor.quality_events (
            id bigserial PRIMARY KEY,
            tenant_id text NOT NULL REFERENCES editor.tenants,
            site_id bigint REFERENCES editor.sites ON DELETE CASCADE,
            at timestamptz NOT NULL DEFAULT now(),
            kind text NOT NULL,
            key text NOT NULL,
            reason text,
            ref jsonb NOT NULL DEFAULT '{}',
            version text
        );
        CREATE UNIQUE INDEX quality_events_once ON editor.quality_events (tenant_id, coalesce(site_id, 0), kind, key);
        CREATE INDEX quality_events_day ON editor.quality_events (tenant_id, site_id, at);
        CREATE TABLE editor.quality_daily (
            tenant_id text NOT NULL REFERENCES editor.tenants,
            site_id bigint NOT NULL REFERENCES editor.sites ON DELETE CASCADE,
            day date NOT NULL,
            metric text NOT NULL,
            value integer NOT NULL,
            detail jsonb,
            version text,
            PRIMARY KEY (tenant_id, site_id, day, metric)
        );
        CREATE TABLE editor.update_suggestions (
            id bigserial PRIMARY KEY,
            tenant_id text NOT NULL REFERENCES editor.tenants,
            site_id bigint NOT NULL REFERENCES editor.sites ON DELETE CASCADE,
            draft_id bigint NOT NULL REFERENCES editor.drafts ON DELETE CASCADE,
            proposal_id bigint NOT NULL REFERENCES editor.proposals ON DELETE CASCADE,
            items jsonb NOT NULL DEFAULT '[]',
            fact text NOT NULL,
            status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'writing', 'done', 'dismissed')),
            created_at timestamptz NOT NULL DEFAULT now(),
            decided_at timestamptz,
            decided_by text
        );
        CREATE INDEX update_suggestions_site ON editor.update_suggestions (tenant_id, site_id, status, created_at);
        ALTER TABLE editor.weekly_reports ADD COLUMN period text NOT NULL DEFAULT 'week';
        ALTER TABLE editor.weekly_reports DROP CONSTRAINT weekly_reports_tenant_id_week_start_key;
        CREATE UNIQUE INDEX weekly_reports_once ON editor.weekly_reports (tenant_id, period, week_start);
        CREATE TABLE editor.diary_entries (
            id bigserial PRIMARY KEY,
            slug text NOT NULL UNIQUE,
            version text,
            state text NOT NULL CHECK (state IN ('draft', 'approved', 'published', 'discarded', 'skipped')),
            entry jsonb NOT NULL DEFAULT '{}',
            channels jsonb NOT NULL DEFAULT '{}',
            note text,
            error text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            decided_by text,
            published_at timestamptz
        );
        """
    )
    for table in ("quality_events", "quality_daily", "update_suggestions"):
        op.execute(tenant_rls(table))
    op.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA editor TO {APP_ROLE}")
    op.execute(f"REVOKE ALL ON editor.diary_entries FROM {APP_ROLE}")
    op.execute(f"REVOKE ALL ON SEQUENCE editor.diary_entries_id_seq FROM {APP_ROLE}")


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE editor.diary_entries;
        DELETE FROM editor.weekly_reports WHERE period <> 'week';
        DROP INDEX editor.weekly_reports_once;
        ALTER TABLE editor.weekly_reports DROP COLUMN period;
        ALTER TABLE editor.weekly_reports ADD CONSTRAINT weekly_reports_tenant_id_week_start_key UNIQUE (tenant_id, week_start);
        DROP TABLE editor.update_suggestions;
        DROP TABLE editor.quality_daily;
        DROP TABLE editor.quality_events;
        """
    )
