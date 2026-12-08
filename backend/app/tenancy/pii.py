"""Field-level PII map for tenant export and erasure (SaaS Wave 5-B).

The map is a plain module constant so it can be asserted by tests and consumed by the
export serializer without reading ORM metadata at import time. Three classes are used:

``SECRET``
    Never leaves the server in any export; always serialised as ``[REDACTED]``. A secret
    that must never appear in a DSAR bundle (password hashes, session tokens, credential
    ciphertext).
``PII``
    Personal data. The tenant owner receives it in an organization export; an individual
    receives their own rows in an account export. It is anonymised by account erasure.
``BEHAVIOR``
    Observation/dimension data (timestamps, counters, pseudo-identifiers). Exported as
    values because it carries no additional identity beyond what the row already ties
    together.

The organization purge itself does not consult this map: it deletes whole tenant rows.
The map exists for export redaction and for the account in-place anonymiser.
"""

from __future__ import annotations

SECRET = 'SECRET'
PII = 'PII'
BEHAVIOR = 'BEHAVIOR'

REDACTED = '[REDACTED]'

# ``table -> {column: classification}``. Only columns that are sensitive are listed; the
# exporter passes every other column through unchanged.
DATA_MAP: dict[str, dict[str, str]] = {
    'accounts': {
        'email': PII,
        'password_hash': SECRET,
        'email_verified_at': BEHAVIOR,
        'last_login_at': BEHAVIOR,
        'failed_attempts': BEHAVIOR,
        'locked_until': BEHAVIOR,
    },
    'users': {
        'username': PII,
        'real_name': PII,
        'sex': PII,
        'phone': PII,
        'email': PII,
        'avatar': PII,
        'dept_id': BEHAVIOR,
    },
    'user_organizations': {
        'invited_by': BEHAVIOR,
        'joined_at': BEHAVIOR,
        'role_rank': BEHAVIOR,
    },
    'sessions': {
        'token_hash': SECRET,
        'account_id': BEHAVIOR,
    },
    'organization_profiles': {
        'display_name': PII,
        'contact_email': PII,
        'contact_phone': PII,
        'description': PII,
    },
    'organization_invitations': {'email': PII},
    'email_verification_tokens': {'email': PII, 'token_hash': SECRET},
    'aigc_conversation': {'title': PII, 'share_id': BEHAVIOR},
    'aigc_message': {'message': PII, 'trace_info': PII, 'attachments': PII},
    'aigc_memory': {'content': PII, 'metadata_json': PII},
    'aigc_run': {'resume_state': PII},
    'aigc_oss': {'original_filename': PII},
    'credentials': {'ciphertext': SECRET},
    'aigc_security_event': {'metadata_json': PII},
    'billing_events': {'payload_json': PII},
    'usage_events': {'resource_id': PII, 'run_id': BEHAVIOR},
    'data_subject_request': {'note': PII, 'download_token': SECRET},
}

# Columns that carry a credential: exported as ``[REDACTED]`` and never restored.
SECRET_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    (table, column)
    for table, columns in DATA_MAP.items()
    for column, kind in columns.items()
    if kind == SECRET
)


def redacted_columns() -> list[str]:
    """Stable, sorted ``table.column`` list for the export manifest."""
    return sorted(f'{table}.{column}' for table, column in SECRET_COLUMNS)


def redact_row(table: str, row: dict) -> dict:
    """Return a copy of ``row`` with every ``SECRET`` column replaced."""
    columns = DATA_MAP.get(table, {})
    return {
        key: (REDACTED if columns.get(key) == SECRET else value)
        for key, value in row.items()
    }


def is_secret(table: str, column: str) -> bool:
    return (table, column) in SECRET_COLUMNS


__all__ = [
    'BEHAVIOR',
    'DATA_MAP',
    'PII',
    'REDACTED',
    'SECRET',
    'SECRET_COLUMNS',
    'is_secret',
    'redact_row',
    'redacted_columns',
]