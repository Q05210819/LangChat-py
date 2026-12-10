"""Record the key version of pending content-check payloads

Revision ID: 0036_content_check_keyver
Revises: 0035_knowledge_hnsw_index
Create Date: 2026-12-08

``aigc_content_check.payload_ciphertext`` holds the original text of a FLAGged request
until a reviewer approves or rejects it. Before this revision the decrypt path ignored any
stored version and always used the currently configured single key
(``LANGNEXA_ENCRYPTION_KEY_VERSION``). With a key ring that is no longer safe: after the
active version moves to ``v2`` a payload written under ``v1`` must still decrypt with the
``v1`` key.

The column is nullable because most rows never carry a payload (ALLOW/BLOCK rows, external
checks, and decided reviews that discard the ciphertext). The backfill only touches rows
that still hold ciphertext.

Backfill rationale: those rows were encrypted by the single configured master key, whose
label was ``LANGNEXA_ENCRYPTION_KEY_VERSION`` (default ``v1``) at write time. The label was
never persisted before this revision, so the best available historical value is the
environment's configured label. It is read here (validated against the same version
pattern used by ``Settings``) rather than hard-coded, so a deployment that already used a
non-default label keeps decryptability. If an operator changed the label *after* writing
old payloads, they must correct ``payload_key_version`` for those rows to the label of the
key that actually produced them before removing that key from the ring — this is called
out in the master-key rotation runbook.

The table is RLS-forced (migration 0029), so on PostgreSQL the backfill sets
``app.tenant_bypass`` locally for its transaction; otherwise a non-BYPASSRLS migration role
would update zero rows.
"""
import os
import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Alembic's PostgreSQL ``alembic_version.version_num`` is VARCHAR(32); keep this id short.
revision: str = "0036_content_check_keyver"
down_revision: str | Sequence[str] | None = "0035_knowledge_hnsw_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Kept in sync with ``app.settings.KEY_VERSION_RE``; duplicated because migrations must not
# import application code that may change under them.
_VERSION_RE = r"^[A-Za-z0-9._-]{1,50}$"


def _legacy_version() -> str:
    version = os.environ.get("LANGNEXA_ENCRYPTION_KEY_VERSION", "v1").strip() or "v1"
    if not re.fullmatch(_VERSION_RE, version):
        raise ValueError(
            "LANGNEXA_ENCRYPTION_KEY_VERSION 不合法：仅允许字母、数字和 . _ -（1-50 字符）"
        )
    return version


def _is_sqlite() -> bool:
    return op.get_context().dialect.name == "sqlite"


def upgrade() -> None:
    op.add_column(
        "aigc_content_check",
        sa.Column("payload_key_version", sa.String(length=50), nullable=True),
    )
    if not _is_sqlite():
        # RLS-forced table: a non-bypass role sees no rows without this local GUC.
        op.execute("SELECT set_config('app.tenant_bypass', 'on', true)")
    version = _legacy_version()
    # ``version`` matched the strict pattern above, so embedding it is injection-safe and
    # keeps the statement usable in both online and ``--sql`` offline generation.
    op.execute(
        "UPDATE aigc_content_check SET payload_key_version = "
        f"'{version}' "
        "WHERE payload_ciphertext IS NOT NULL AND payload_key_version IS NULL"
    )


def downgrade() -> None:
    if _is_sqlite():
        with op.batch_alter_table("aigc_content_check") as batch:
            batch.drop_column("payload_key_version")
    else:
        op.drop_column("aigc_content_check", "payload_key_version")
