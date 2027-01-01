"""project scoping: add project_id to config-root tables

Phase MP.2 — Multi-Project support. Adds `project_id` to every config-root
table and denormalizes it onto `devices` and `tags` (so list endpoints and
historian scoping filter on one indexed column, matching the existing
device_id/register_block_id denormalization philosophy).

Data tables (tag_values, latest_tag_values, store_forward_queue, alarm/report/
calc state) are intentionally NOT touched: they are scoped by membership
(their tag/device already belongs to a project), which keeps the TimescaleDB
hypertable and the hot write path unchanged.

Backfill: every existing row is assigned to the Default Project (0087). After
backfill, project_id is set NOT NULL.

Name uniqueness that was global becomes per-project, so two projects can reuse
a name (e.g. both can have a 'MODBUS_NETWORK_01'): channels, devices, groups,
opc_sources, report_definitions, report_destinations.

Revision ID: 0088_project_scoping
Revises: 0087_projects_table
"""
import sqlalchemy as sa
from alembic import op

revision = "0088_project_scoping"
down_revision = "0087_projects_table"
branch_labels = None
depends_on = None

# Config-root + denormalized tables that gain a project_id.
_SCOPED_TABLES = [
    "channels",
    "devices",
    "tags",
    "opc_sources",
    "groups",
    "computed_tags",
    "alarm_rules",
    "report_definitions",
    "report_triggers",
    "report_destinations",
    "report_batches",
    "trend_views",
    "pair_tags",
]

# (table, old global-unique constraint, new per-project unique cols).
_NAME_UNIQUE_REWORK = [
    ("channels", "channels_name_key", ["project_id", "name"]),
    ("devices", "devices_name_key", ["project_id", "name"]),
    ("groups", "groups_name_key", ["project_id", "name"]),
    ("opc_sources", "opc_sources_name_key", ["project_id", "name"]),
    ("report_definitions", "report_definitions_name_key", ["project_id", "name"]),
    ("report_destinations", "report_destinations_name_key", ["project_id", "name"]),
]

_DEFAULT = "(SELECT id FROM projects WHERE is_default = true)"


def upgrade() -> None:
    for t in _SCOPED_TABLES:
        op.add_column(t, sa.Column("project_id", sa.Integer(), nullable=True))
        op.execute(f"UPDATE {t} SET project_id = {_DEFAULT} WHERE project_id IS NULL")
        op.alter_column(t, "project_id", nullable=False)
        op.create_foreign_key(
            f"fk_{t}_project", t, "projects",
            ["project_id"], ["id"], ondelete="RESTRICT",
        )
        op.create_index(f"ix_{t}_project", t, ["project_id"])

    # Swap global name-uniqueness for per-project uniqueness.
    for table, old_constraint, cols in _NAME_UNIQUE_REWORK:
        op.drop_constraint(old_constraint, table, type_="unique")
        op.create_unique_constraint(f"uq_{table}_project_name", table, cols)


def downgrade() -> None:
    for table, old_constraint, _cols in _NAME_UNIQUE_REWORK:
        op.drop_constraint(f"uq_{table}_project_name", table, type_="unique")
        op.create_unique_constraint(old_constraint, table, ["name"])

    for t in _SCOPED_TABLES:
        op.drop_index(f"ix_{t}_project", table_name=t)
        op.drop_constraint(f"fk_{t}_project", t, type_="foreignkey")
        op.drop_column(t, "project_id")
