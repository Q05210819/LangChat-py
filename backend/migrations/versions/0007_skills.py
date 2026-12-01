"""skill packages and immutable version snapshots

Revision ID: 0007_skills
Revises: 0006_jobs_vectors
Create Date: 2026-12-01

Explicit DDL mirroring app/skills/entities.py. A skill row points at its current
version; every edit appends a new version row whose workspace directory is never
mutated. Workspace files themselves are not tracked by the database.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_skills"
down_revision: str | Sequence[str] | None = "0006_jobs_vectors"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDIT_COLUMNS = (
    sa.Column("creator", sa.String(50), nullable=True),
    sa.Column("updater", sa.String(50), nullable=True),
    sa.Column("create_time", sa.BigInteger(), nullable=False),
    sa.Column("update_time", sa.BigInteger(), nullable=False),
)


def upgrade() -> None:
    op.create_table(
        "aigc_skill",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("version", sa.String(50), nullable=True),
        sa.Column("entry_file", sa.String(255), nullable=False),
        sa.Column("license", sa.String(100), nullable=True),
        sa.Column("tags", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("visibility", sa.String(20), nullable=False),
        sa.Column("current_version_id", sa.String(50), nullable=True),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("package_size", sa.BigInteger(), nullable=False),
        sa.Column("oss_filename", sa.String(500), nullable=True),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *AUDIT_COLUMNS,
        sa.PrimaryKeyConstraint("id", name="aigc_skill_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_skill_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_skill_owner_id_fkey",
        ),
    )
    op.create_index("ix_aigc_skill_organization_id", "aigc_skill", ["organization_id"])
    op.create_index("ix_aigc_skill_owner_id", "aigc_skill", ["owner_id"])

    op.create_table(
        "aigc_skill_version",
        sa.Column("skill_id", sa.String(50), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("workspace_path", sa.String(1000), nullable=False),
        sa.Column("entry_file", sa.String(255), nullable=False),
        sa.Column("metadata_json", sa.Text(), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("package_size", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *AUDIT_COLUMNS,
        sa.PrimaryKeyConstraint("id", name="aigc_skill_version_pkey"),
        sa.UniqueConstraint("skill_id", "version_no"),
        sa.ForeignKeyConstraint(
            ["skill_id"], ["aigc_skill.id"], ondelete="CASCADE",
            name="aigc_skill_version_skill_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_skill_version_skill_id", "aigc_skill_version", ["skill_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_aigc_skill_version_skill_id", table_name="aigc_skill_version")
    op.drop_table("aigc_skill_version")
    op.drop_index("ix_aigc_skill_owner_id", table_name="aigc_skill")
    op.drop_index("ix_aigc_skill_organization_id", table_name="aigc_skill")
    op.drop_table("aigc_skill")
