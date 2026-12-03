"""Governance: model routing, quotas, content safety, cost alerts and security audit

Revision ID: 0018_governance
Revises: 0017_memory
Create Date: 2026-12-03

Adds the M5 WS8 storage surface (nine new tables, all empty on upgrade):

* ``aigc_model_route`` — explicit scene/capability routing with an ordered fallback list.
* ``aigc_quota`` — token/cost limits per subject over a window.
* ``aigc_quota_reservation`` — pre-call reservation, settled against real usage.
* ``aigc_cost_alert`` / ``aigc_cost_alert_event`` — threshold config and deduped events.
* ``aigc_notification`` — in-app notifications for alert recipients.
* ``aigc_content_policy`` / ``aigc_content_check`` — per-scope policy and per-category checks.
* ``aigc_security_event`` — append-only redacted audit trail.

Every table carries an organization (department optional where it scopes stricter rules).
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018_governance"
down_revision: str | Sequence[str] | None = "0017_memory"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _audit() -> list[sa.Column]:
    return [
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "aigc_model_route",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("scene", sa.String(100), nullable=False),
        sa.Column("capability", sa.String(50), nullable=False),
        sa.Column("primary_model_id", sa.String(50), nullable=False),
        sa.Column("fallback_model_ids_json", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_model_route_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_model_route_organization_id_fkey",
        ),
    )
    for column in ("organization_id", "department_id"):
        op.create_index(f"ix_aigc_model_route_{column}", "aigc_model_route", [column])

    op.create_table(
        "aigc_quota",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("subject_type", sa.String(20), nullable=False),
        sa.Column("subject_id", sa.String(50), nullable=False),
        sa.Column("window_kind", sa.String(20), nullable=False),
        sa.Column("window_start", sa.BigInteger(), nullable=True),
        sa.Column("token_limit", sa.Integer(), nullable=True),
        sa.Column("cost_limit", sa.Numeric(16, 6), nullable=True),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_quota_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_quota_organization_id_fkey",
        ),
    )
    for column in ("organization_id", "department_id", "subject_id"):
        op.create_index(f"ix_aigc_quota_{column}", "aigc_quota", [column])

    op.create_table(
        "aigc_quota_reservation",
        sa.Column("quota_id", sa.String(50), nullable=False),
        sa.Column("run_id", sa.String(50), nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("reserved_tokens", sa.Integer(), nullable=True),
        sa.Column("reserved_amount", sa.Numeric(16, 6), nullable=True),
        sa.Column("actual_tokens", sa.Integer(), nullable=True),
        sa.Column("actual_amount", sa.Numeric(16, 6), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("unknown_usage", sa.Boolean(), nullable=False),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_quota_reservation_pkey"),
        sa.UniqueConstraint(
            "run_id", "quota_id", name="uq_aigc_quota_reservation_run_quota",
        ),
        sa.ForeignKeyConstraint(
            ["quota_id"], ["aigc_quota.id"], ondelete="CASCADE",
            name="aigc_quota_reservation_quota_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["aigc_run.id"], ondelete="CASCADE",
            name="aigc_quota_reservation_run_id_fkey",
        ),
    )
    for column in ("quota_id", "run_id", "idempotency_key", "status"):
        op.create_index(
            f"ix_aigc_quota_reservation_{column}", "aigc_quota_reservation", [column],
        )

    op.create_table(
        "aigc_cost_alert",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("metric", sa.String(20), nullable=False),
        sa.Column("threshold", sa.Numeric(16, 6), nullable=False),
        sa.Column("window_kind", sa.String(20), nullable=False),
        sa.Column("recipient_user_ids_json", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_cost_alert_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_cost_alert_organization_id_fkey",
        ),
    )
    for column in ("organization_id", "department_id"):
        op.create_index(f"ix_aigc_cost_alert_{column}", "aigc_cost_alert", [column])

    op.create_table(
        "aigc_cost_alert_event",
        sa.Column("alert_id", sa.String(50), nullable=False),
        sa.Column("window_key", sa.String(50), nullable=False),
        sa.Column("observed_value", sa.Numeric(16, 6), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("notification_id", sa.String(50), nullable=True),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_cost_alert_event_pkey"),
        sa.UniqueConstraint(
            "idempotency_key", name="uq_aigc_cost_alert_event_idempotency",
        ),
        sa.ForeignKeyConstraint(
            ["alert_id"], ["aigc_cost_alert.id"], ondelete="CASCADE",
            name="aigc_cost_alert_event_alert_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_cost_alert_event_alert_id", "aigc_cost_alert_event", ["alert_id"],
    )

    op.create_table(
        "aigc_notification",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("recipient_user_id", sa.String(50), nullable=False),
        sa.Column("category", sa.String(50), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("redacted_body", sa.Text(), nullable=False),
        sa.Column("resource_kind", sa.String(50), nullable=True),
        sa.Column("resource_id", sa.String(50), nullable=True),
        sa.Column("read_at", sa.BigInteger(), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_notification_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_notification_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["recipient_user_id"], ["users.id"],
            name="aigc_notification_recipient_user_id_fkey",
        ),
    )
    for column in ("organization_id", "recipient_user_id"):
        op.create_index(f"ix_aigc_notification_{column}", "aigc_notification", [column])

    op.create_table(
        "aigc_content_policy",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("category", sa.String(50), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("threshold", sa.Double(), nullable=False),
        sa.Column("calibration_id", sa.String(100), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_content_policy_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_content_policy_organization_id_fkey",
        ),
    )
    for column in ("organization_id", "department_id"):
        op.create_index(
            f"ix_aigc_content_policy_{column}", "aigc_content_policy", [column],
        )

    op.create_table(
        "aigc_content_check",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("run_id", sa.String(50), nullable=True),
        sa.Column("message_id", sa.String(50), nullable=True),
        sa.Column("policy_id", sa.String(50), nullable=True),
        sa.Column("policy_version", sa.Integer(), nullable=True),
        sa.Column("direction", sa.String(20), nullable=False),
        sa.Column("category", sa.String(50), nullable=False),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("raw_score", sa.Double(), nullable=True),
        sa.Column("calibrated_score", sa.Double(), nullable=True),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("redacted_excerpt", sa.Text(), nullable=True),
        sa.Column("payload_ciphertext", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.String(50), nullable=True),
        sa.Column("reviewed_at", sa.BigInteger(), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_content_check_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_content_check_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["aigc_run.id"], ondelete="SET NULL",
            name="aigc_content_check_run_id_fkey",
        ),
    )
    for column in ("organization_id", "run_id", "policy_id", "category", "status"):
        op.create_index(
            f"ix_aigc_content_check_{column}", "aigc_content_check", [column],
        )

    op.create_table(
        "aigc_security_event",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("actor", sa.String(50), nullable=True),
        sa.Column("resource_kind", sa.String(50), nullable=True),
        sa.Column("resource_id", sa.String(50), nullable=True),
        sa.Column("action", sa.String(100), nullable=False),
        sa.Column("decision", sa.String(20), nullable=False),
        sa.Column("request_id", sa.String(100), nullable=True),
        sa.Column("run_id", sa.String(50), nullable=True),
        sa.Column("policy_version", sa.String(100), nullable=True),
        sa.Column("metadata_json", sa.Text(), nullable=False),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_security_event_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_security_event_organization_id_fkey",
        ),
    )
    for column in ("organization_id", "department_id", "request_id", "run_id"):
        op.create_index(
            f"ix_aigc_security_event_{column}", "aigc_security_event", [column],
        )


def downgrade() -> None:
    for column in ("organization_id", "department_id", "request_id", "run_id"):
        op.drop_index(
            f"ix_aigc_security_event_{column}", table_name="aigc_security_event",
        )
    op.drop_table("aigc_security_event")

    for column in ("organization_id", "run_id", "policy_id", "category", "status"):
        op.drop_index(
            f"ix_aigc_content_check_{column}", table_name="aigc_content_check",
        )
    op.drop_table("aigc_content_check")

    for column in ("organization_id", "department_id"):
        op.drop_index(
            f"ix_aigc_content_policy_{column}", table_name="aigc_content_policy",
        )
    op.drop_table("aigc_content_policy")

    for column in ("organization_id", "recipient_user_id"):
        op.drop_index(f"ix_aigc_notification_{column}", table_name="aigc_notification")
    op.drop_table("aigc_notification")

    op.drop_index(
        "ix_aigc_cost_alert_event_alert_id", table_name="aigc_cost_alert_event",
    )
    op.drop_table("aigc_cost_alert_event")

    for column in ("organization_id", "department_id"):
        op.drop_index(f"ix_aigc_cost_alert_{column}", table_name="aigc_cost_alert")
    op.drop_table("aigc_cost_alert")

    for column in ("quota_id", "run_id", "idempotency_key", "status"):
        op.drop_index(
            f"ix_aigc_quota_reservation_{column}", table_name="aigc_quota_reservation",
        )
    op.drop_table("aigc_quota_reservation")

    for column in ("organization_id", "department_id", "subject_id"):
        op.drop_index(f"ix_aigc_quota_{column}", table_name="aigc_quota")
    op.drop_table("aigc_quota")

    for column in ("organization_id", "department_id"):
        op.drop_index(f"ix_aigc_model_route_{column}", table_name="aigc_model_route")
    op.drop_table("aigc_model_route")
