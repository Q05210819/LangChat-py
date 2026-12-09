"""Query-review DTO: decryption failures must be typed, not silently reported as ``[]``.

The summary contains only parameter names and inferred types. Neither the plaintext value
nor the ciphertext may appear in the DTO, matching the execute path's loud failure.
"""

from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.analysis.entities import QueryReview
from app.analysis.reviews import QueryReviewService
from app.settings import Settings


def _service() -> QueryReviewService:
    return QueryReviewService(Settings(
        _env_file=None,
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
    ))


def _review(**overrides) -> QueryReview:
    fields = {
        'id': 'qr-lifecycle',
        'organization_id': 'org-lifecycle',
        'datasource_id': 'ds-lifecycle',
        'requester_id': 'user-lifecycle',
        'status': 'PENDING',
        'risk_reasons_json': '[]',
        'sql_template_with_bind_names': 'SELECT :name',
        'sql_hash': 'a' * 64,
    }
    fields.update(overrides)
    return QueryReview(**fields)


def test_bind_summary_is_typed_and_value_free():
    service = _service()
    encrypted = service.credentials.encrypt(
        '{"tenant_id": "fake-tenant", "limit": 10, "trace": true}'
    )

    dto = service.dto(_review(
        bind_params_ciphertext=encrypted.ciphertext,
        bind_params_key_version=encrypted.key_version,
    ))

    assert dto['bindParamSummaryStatus'] == 'available'
    assert dto['bindParamSummary'] == [
        {'name': 'tenant_id', 'type': 'STRING'},
        {'name': 'limit', 'type': 'INTEGER'},
        {'name': 'trace', 'type': 'BOOLEAN'},
    ]
    rendered = repr(dto)
    assert 'fake-tenant' not in rendered
    assert encrypted.ciphertext not in rendered


def test_bind_summary_empty_when_no_parameters_were_stored():
    dto = _service().dto(_review())

    assert dto['bindParamSummaryStatus'] == 'empty'
    assert dto['bindParamSummary'] == []


def test_bind_summary_unknown_key_version_is_unavailable():
    service = _service()
    encrypted = service.credentials.encrypt('{"tenant_id": "fake-tenant"}')

    dto = service.dto(_review(
        bind_params_ciphertext=encrypted.ciphertext,
        bind_params_key_version='v9',
    ))

    assert dto['bindParamSummaryStatus'] == 'unavailable'
    assert dto['bindParamSummary'] is None
    assert 'fake-tenant' not in repr(dto)
    assert encrypted.ciphertext not in repr(dto)


def test_bind_summary_corrupt_ciphertext_is_unavailable():
    service = _service()

    dto = service.dto(_review(
        bind_params_ciphertext='fake-not-a-ciphertext',
        bind_params_key_version=service.credentials.version,
    ))

    assert dto['bindParamSummaryStatus'] == 'unavailable'
    assert dto['bindParamSummary'] is None
    assert 'fake-not-a-ciphertext' not in repr(dto)


def test_bind_summary_non_object_payload_is_unavailable():
    service = _service()
    encrypted = service.credentials.encrypt('["fake-array-value"]')

    dto = service.dto(_review(
        bind_params_ciphertext=encrypted.ciphertext,
        bind_params_key_version=encrypted.key_version,
    ))

    assert dto['bindParamSummaryStatus'] == 'unavailable'
    assert dto['bindParamSummary'] is None
    assert 'fake-array-value' not in repr(dto)
    assert encrypted.ciphertext not in repr(dto)