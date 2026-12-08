"""Alembic head is resolved from the migration scripts, never hardcoded."""

import pytest
from alembic.script import ScriptDirectory

from app.backup.alembic import MIGRATIONS_DIR, AlembicHeadError, alembic_head


def test_head_matches_the_script_directory():
    alembic_head.cache_clear()
    expected = ','.join(sorted(ScriptDirectory(str(MIGRATIONS_DIR)).get_heads()))
    assert alembic_head() == expected
    assert expected


def test_head_is_not_the_old_hardcoded_revision():
    alembic_head.cache_clear()
    assert alembic_head() != '0033_tenant_lifecycle'


def test_invalid_directory_fails_closed(tmp_path):
    alembic_head.cache_clear()
    with pytest.raises(AlembicHeadError):
        alembic_head(str(tmp_path))