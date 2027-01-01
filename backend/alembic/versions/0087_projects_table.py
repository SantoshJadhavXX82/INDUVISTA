"""projects: multi-project containers + users.active_project_id

Phase MP.1 — Multi-Project support. Introduces the `projects` table: a
top-level container ("plant/site") that owns a project's channels, devices,
tags, OPC sources, groups, calc tags, alarm rules, reports and trends
(project_id is added to those config roots in 0088).

This migration is the foundation and is backward-safe:
  * Creates `projects` and seeds exactly one row, the **Default Project**
    (is_default = true), which 0088 assigns every existing config row to.
  * Adds `users.active_project_id` (nullable FK) and points all existing
    users at the Default Project so the app has an active context on day one.

`status` is 'active' | 'archived'. Archiving is a reversible soft-delete:
the project and its config are hidden and its devices stop being polled, but
all time-series data is retained (see 0088 + worker changes).

Revision ID: 0087_projects_table
Revises: 0086_report_records_signature
"""
import sqlalchemy as sa
from alembic import op

revision = "0087_projects_table"
down_revision = "0086_report_records_signature"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        # Short stable identifier (used by the seeder / config JSON). Unique.
        sa.Column("code", sa.String(length=64), nullable=False, unique=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="active"),
        # Exactly one row is the default; it can never be archived or deleted.
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("status IN ('active', 'archived')", name="ck_projects_status"),
    )
    # At most one default project. Partial unique index over is_default = true.
    op.execute(
        "CREATE UNIQUE INDEX uq_projects_single_default "
        "ON projects (is_default) WHERE is_default = true"
    )

    # Seed the Default Project. Everything that exists today belongs to it.
    op.execute(
        "INSERT INTO projects (code, name, description, status, is_default) "
        "VALUES ('default', 'Default Project', "
        "'Auto-created home for all pre-existing configuration.', "
        "'active', true)"
    )

    # Per-user active project selection. Nullable FK; resolved server-side by
    # the get_active_project_id dependency (header > this column > default).
    op.add_column(
        "users",
        sa.Column("active_project_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_users_active_project",
        "users", "projects",
        ["active_project_id"], ["id"],
        ondelete="SET NULL",
    )
    op.execute(
        "UPDATE users SET active_project_id = "
        "(SELECT id FROM projects WHERE is_default = true)"
    )


def downgrade() -> None:
    op.drop_constraint("fk_users_active_project", "users", type_="foreignkey")
    op.drop_column("users", "active_project_id")
    op.execute("DROP INDEX IF EXISTS uq_projects_single_default")
    op.drop_table("projects")
