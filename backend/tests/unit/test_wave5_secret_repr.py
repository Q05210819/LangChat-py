"""Wave 5-F regression tests for secret handling outside the MCP/connector routers.

These lock the smaller but easy-to-regress guarantees:

* sensitive dataclasses never render their secrets through ``repr`` (so a stray log or
  traceback cannot leak them);
* the log-only mailer redacts token-shaped content before it reaches the log while the
  in-memory outbox still holds the raw message;
* the audit redactor is recursive, case-insensitive, depth-limited and size-capped;
* the model / datasource / agent-key DTOs keep returning empty or hint-only credentials.
"""

import json
import logging

from app.agents.api_keys import AgentApiKeyService
from app.agents.entities import AgentApiKey
from app.analysis.datasources import DatasourceService
from app.analysis.entities import Datasource
from app.governance.audit import TRUNCATED_METADATA, _redact
from app.mailer import LogMailer, MailMessage
from app.models.entities import Model
from app.models.service import ModelService
from app.models.types import ModelConfig
from app.settings import Settings
from app.tools.mcp_stdio import StdioLaunch


def test_model_config_repr_hides_credentials():
    config = ModelConfig(
        provider='openai', type='CHAT', model='gpt-x',
        api_key='sk-repr-secret-value', secret_key='raw-secret-key',
    )
    text = repr(config)
    assert 'sk-repr-secret-value' not in text
    assert 'raw-secret-key' not in text
    # The values remain usable by adapters; only their repr is suppressed.
    assert config.api_key == 'sk-repr-secret-value'
    assert config.secret_key == 'raw-secret-key'


def test_stdio_launch_repr_hides_args_and_env():
    launch = StdioLaunch(
        command='docker', args=('run', '-e', 'API_TOKEN=argv-secret'),
        env={'SECRET_TOKEN': 'env-secret-value'}, container_name='langnexa-mcp-1',
    )
    text = repr(launch)
    assert 'argv-secret' not in text
    assert 'env-secret-value' not in text
    assert launch.args == ('run', '-e', 'API_TOKEN=argv-secret')
    assert launch.env == {'SECRET_TOKEN': 'env-secret-value'}


def test_mail_message_repr_hides_body():
    message = MailMessage(
        to='user@example.com', subject='Verify your email',
        body='token=SuperSecretValue123',
    )
    text = repr(message)
    assert 'SuperSecretValue123' not in text
    assert 'Verify your email' in text
    assert message.body == 'token=SuperSecretValue123'


async def test_log_mailer_redacts_tokens_before_logging(caplog):
    caplog.set_level(logging.INFO, logger='app.mailer')
    mailer = LogMailer()
    body = (
        'Please verify your address: '
        'https://app.example.com/verify?token=SuperSecretToken1234567890 now'
    )
    await mailer.send(MailMessage(
        to='user@example.com', subject='Verify your email', body=body,
    ))

    assert 'SuperSecretToken1234567890' not in caplog.text
    assert 'Verify your email' in caplog.text
    # The outbox keeps the real body so a real SMTP backend would still deliver it.
    assert mailer.outbox[0].body == body


def test_audit_redact_is_recursive_and_case_insensitive():
    metadata = {
        'Authorization': 'Bearer abcdef123456',
        'outer': {'accessToken': 'tok-live-123', 'Cookie': 'sid=xyz', 'safe': 'keep'},
        'items': [{'secretKey': 'sk-live-abcdef'}, {'note': 'ok'}],
    }
    clean = json.loads(_redact(metadata))
    # Sensitive keys are dropped entirely (recursively, case-insensitively), while
    # non-sensitive siblings survive so the audit entry stays useful.
    assert 'Authorization' not in clean
    assert 'accessToken' not in clean['outer']
    assert 'Cookie' not in clean['outer']
    assert clean['outer']['safe'] == 'keep'
    assert clean['items'][0] == {}
    assert clean['items'][1]['note'] == 'ok'

    dumped = _redact(metadata)
    for secret in ('abcdef123456', 'tok-live-123', 'sk-live-abcdef', 'sid=xyz'):
        assert secret not in dumped


def test_audit_redact_depth_limited_and_truncated():
    deep = {'token': 'deep-secret-value'}
    for _ in range(10):
        deep = {'level': deep}
    # Past the depth cap the whole subtree is dropped, so the leaf secret never survives.
    assert 'deep-secret-value' not in _redact(deep)

    oversized = {'blob': 'x' * (20 * 1024)}
    assert _redact(oversized) == TRUNCATED_METADATA


def test_model_dto_never_returns_credentials():
    settings = Settings(_env_file=None)
    row = Model(
        id='model-1', organization_id='org', name='GPT', type='CHAT',
        provider='openai', model='gpt-x', create_time=1, update_time=1,
    )
    dto = ModelService(settings).dto(row)
    assert dto.api_key == ''
    assert dto.secret_key == ''


def test_datasource_dto_never_returns_password():
    settings = Settings(_env_file=None)
    row = Datasource(
        id='ds-1', organization_id='org', name='analytics', db_type='POSTGRESQL',
        create_time=1, update_time=1,
    )
    dto = DatasourceService(settings).dto(row)
    assert dto.password == ''


def test_agent_api_key_dto_returns_hint_only():
    row = AgentApiKey(
        id='key-1', organization_id='org', agent_id='agent-1',
        key_hash='raw-hash-not-for-display', key_hint='sk-...wxyz',
        status='ENABLED', create_time=1, update_time=1,
    )
    # ``dto`` only reads the row, so no live Database is needed.
    service = AgentApiKeyService.__new__(AgentApiKeyService)
    dto = service.dto(row)
    assert dto.api_key == 'sk-...wxyz'
    assert dto.api_key != 'raw-hash-not-for-display'