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
    # Subject-owned assets added to the account bundle with the erase/export parity work.
    'aigc_agent': {
        'agent_name': PII,
        'description': PII,
        'avatar': PII,
        'system_prompt': PII,
        'welcome_message': PII,
        'default_suggestions': PII,
        'model_config_json': PII,
        'meta_json': PII,
    },
    # Only the lookup hash, not the plaintext key, ever reaches the bundle.
    'aigc_agent_api_key': {'key_hash': SECRET},
    'aigc_agent_revision': {'definition': PII},
    'aigc_skill': {
        'name': PII,
        'title': PII,
        'description': PII,
        'tags': PII,
    },
    'aigc_skill_version': {'metadata_json': PII, 'actions_json': PII},
    'aigc_workflow': {'name': PII, 'description': PII},
    'aigc_workflow_revision': {'definition_json': PII},
    'aigc_workflow_template': {'name': PII},
    'aigc_workflow_template_revision': {'definition_json': PII},
    'aigc_prompt_template': {'name': PII},
    'aigc_prompt_template_revision': {'content': PII, 'variables_json': PII},
    # ``url`` may embed a password in the connection string, so it is a credential.
    'aigc_datasource': {
        'name': PII,
        'host': PII,
        'url': SECRET,
        'username': PII,
        'structure_json': PII,
        'remark': PII,
    },
    'aigc_semantic_model': {'name': PII},
    'aigc_semantic_model_revision': {'definition_json': PII},
    'aigc_query_review': {
        'risk_reasons_json': PII,
        'sql_template_with_bind_names': PII,
        'bind_params_ciphertext': SECRET,
        'decision_note': PII,
    },
    'aigc_business_connector': {
        'name': PII,
        'base_url': PII,
        'allowed_read_operations_json': PII,
        'semantic_mapping_json': PII,
    },
    'aigc_openapi_connector': {'name': PII, 'base_url': PII, 'spec_json': PII},
    'aigc_custom_tool': {
        'name': PII,
        'description': PII,
        'url_template': PII,
        'parameters_json': PII,
        'header_credential_refs_json': PII,
    },
    'aigc_a2a_peer': {
        'name': PII,
        'card_url': PII,
        'interface_url': PII,
        'allowed_skills_json': PII,
    },
    # ``headers``/``mcp_json`` carry environment credentials; ``docker_host`` may too.
    'aigc_mcp': {
        'description': PII,
        'sse_url': PII,
        'headers': SECRET,
        'mcp_json': SECRET,
        'docker_host': PII,
    },
    'aigc_knowledge': {'name': PII, 'description': PII},
    'aigc_docs': {'name': PII, 'url': PII, 'content': PII},
    'aigc_notification': {'title': PII, 'redacted_body': PII},
    'aigc_content_check': {'redacted_excerpt': PII, 'payload_ciphertext': SECRET},
    'aigc_run_event': {'payload': PII},
    'aigc_media_task': {'request_snapshot': PII},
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