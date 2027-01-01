"""project_id auto-fill triggers (keep every insert path working)

Phase MP.3 — Multi-Project support. 0088 made project_id NOT NULL on the
scoped tables, but rows are inserted from many code paths (register blocks,
bulk/OPC tag import, the seeder, duplicate helpers) that don't know about
projects. These BEFORE INSERT triggers fill project_id when the caller leaves
it NULL, so no insert path breaks:

  * root config tables  → the Default Project
  * devices             → their channel's project (fallback Default)
  * tags                → their device's project (fallback Default)

Explicit project_id from the API (e.g. a channel created under the active
project) always wins — the trigger only fires when project_id IS NULL.

Revision ID: 0089_project_id_triggers
Revises: 0088_project_scoping
"""
from alembic import op

revision = "0089_project_id_triggers"
down_revision = "0088_project_scoping"
branch_labels = None
depends_on = None

# Root tables default to the Default Project when project_id is omitted.
_DEFAULT_TABLES = [
    "channels", "opc_sources", "groups", "computed_tags", "alarm_rules",
    "report_definitions", "report_triggers", "report_destinations",
    "report_batches", "trend_views", "pair_tags",
]


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION trg_project_id_default() RETURNS trigger AS $$
        BEGIN
          IF NEW.project_id IS NULL THEN
            NEW.project_id := (SELECT id FROM projects WHERE is_default = true LIMIT 1);
          END IF;
          RETURN NEW;
        END$$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION trg_project_id_from_channel() RETURNS trigger AS $$
        BEGIN
          IF NEW.project_id IS NULL THEN
            NEW.project_id := COALESCE(
              (SELECT project_id FROM channels WHERE id = NEW.channel_id),
              (SELECT id FROM projects WHERE is_default = true LIMIT 1));
          END IF;
          RETURN NEW;
        END$$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION trg_project_id_from_device() RETURNS trigger AS $$
        BEGIN
          IF NEW.project_id IS NULL THEN
            NEW.project_id := COALESCE(
              (SELECT project_id FROM devices WHERE id = NEW.device_id),
              (SELECT id FROM projects WHERE is_default = true LIMIT 1));
          END IF;
          RETURN NEW;
        END$$ LANGUAGE plpgsql;
    """)

    for t in _DEFAULT_TABLES:
        op.execute(
            f"CREATE TRIGGER {t}_project_id_default BEFORE INSERT ON {t} "
            f"FOR EACH ROW EXECUTE FUNCTION trg_project_id_default();"
        )
    op.execute(
        "CREATE TRIGGER devices_project_id_fill BEFORE INSERT ON devices "
        "FOR EACH ROW EXECUTE FUNCTION trg_project_id_from_channel();"
    )
    op.execute(
        "CREATE TRIGGER tags_project_id_fill BEFORE INSERT ON tags "
        "FOR EACH ROW EXECUTE FUNCTION trg_project_id_from_device();"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS tags_project_id_fill ON tags")
    op.execute("DROP TRIGGER IF EXISTS devices_project_id_fill ON devices")
    for t in _DEFAULT_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {t}_project_id_default ON {t}")
    op.execute("DROP FUNCTION IF EXISTS trg_project_id_from_device()")
    op.execute("DROP FUNCTION IF EXISTS trg_project_id_from_channel()")
    op.execute("DROP FUNCTION IF EXISTS trg_project_id_default()")
