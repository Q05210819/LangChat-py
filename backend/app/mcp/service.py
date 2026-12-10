"""MCP configuration CRUD and run-time resolution.

Rows are organization-scoped. Any authenticated member may read the catalog (agents bind
servers by id), while create/update/delete require ``aigc:mcp:list``. Runtime resolution
re-reads the row on every run, so a rotated header or changed endpoint can never be served
from a previous run's connection.

Secrets are never stored in the row columns. Header values and secret-looking ``env``
values inside ``mcpJson`` are saved as :class:`Credential` rows (Fernet-encrypted at rest);
the row keeps only credential ids. Responses always mask them, and the plaintext exists in
memory only for the run-time connector. Legacy rows sealed with the old envelope (or still
plaintext) stay readable but are tightened by ``python -m app.mcp.rekey``.
"""

from __future__ import annotations

import json
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import Credential, now_ms
from app.auth.principal import Principal
from app.connectors.openapi import validate_url
from app.mcp.entities import McpServer
from app.mcp.schemas import TRANSPORTS, McpDTO, McpInput

DEFAULT_TRANSPORT = 'HTTP'
MASK = '***'
ENVELOPE_KEY = '__mcp_headers_v1__'
HEADER_REFS_KEY = '__mcp_header_refs_v1__'
CREDENTIAL_REF_KEY = '$credential'

_SECRET_ENV = re.compile(r'TOKEN|KEY|SECRET|PASSWORD|AUTH|CREDENTIAL', re.IGNORECASE)
_IMAGE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,499}$')


def _tags_text(value) -> str:
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        text = str(value).strip()
        if not text:
            return '[]'
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = [part.strip() for part in text.split(',') if part.strip()]
        items = parsed if isinstance(parsed, list) else [parsed]
    cleaned = [str(item).strip() for item in items if str(item).strip()]
    return json.dumps(cleaned, ensure_ascii=False)


def _text_object(value, field: str) -> str:
    if isinstance(value, dict):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return ''
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PlatformError('COMMON_400', f'{field} 必须是 JSON 对象', 400) from exc
    if not isinstance(parsed, dict):
        raise PlatformError('COMMON_400', f'{field} 必须是 JSON 对象', 400)
    return json.dumps(parsed, ensure_ascii=False)


def parse_headers(raw: str | None) -> dict[str, str]:
    """Headers are configuration, not secrets storage; malformed values are ignored."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): str(value) for key, value in parsed.items()}


def is_credential_ref(value) -> bool:
    """True for the ``{"$credential": id}`` marker left in ``mcpJson`` env values."""
    return isinstance(value, dict) and set(value) == {CREDENTIAL_REF_KEY}


def _validate_image(value: str) -> str:
    image = (value or '').strip()
    if not image or not _IMAGE.match(image):
        raise PlatformError('MCP_CONFIG_INVALID', 'dockerImage 不是合法的镜像名', 400)
    return image


class McpService:
    def __init__(self, credentials: CredentialService | None = None) -> None:
        self.credentials = credentials

    def _can_encrypt(self) -> bool:
        return self.credentials is not None and self.credentials.cipher is not None

    def _require_encryption(self) -> CredentialService:
        if not self._can_encrypt():
            raise PlatformError(
                'ENCRYPTION_KEY_REQUIRED',
                '未配置加密主密钥，无法安全保存 MCP 凭据；请配置 '
                'LANGNEXA_ENCRYPTION_MASTER_KEY 或 LANGNEXA_ENCRYPTION_KEYS',
                503,
            )
        return self.credentials

    def _seal(self, plaintext: str | None) -> str | None:
        """Seal raw header JSON with the deployment key (legacy envelope writer).

        New rows store per-header credentials instead. This stays fail-closed: a non-empty
        header object can never be written as plaintext without the master key.
        """
        if not plaintext:
            return plaintext
        if not parse_headers(plaintext):
            return plaintext
        credentials = self._require_encryption()
        secret = credentials.encrypt(plaintext)
        return json.dumps(
            {ENVELOPE_KEY: secret.ciphertext, 'v': secret.key_version},
            ensure_ascii=False,
        )

    def _open(self, raw: str | None) -> str | None:
        """Return the plaintext header JSON; transparently unwrap an encrypted envelope."""
        if not raw:
            return raw
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if not isinstance(parsed, dict) or ENVELOPE_KEY not in parsed:
            return raw
        credentials = self._require_encryption()
        ciphertext = parsed.get(ENVELOPE_KEY)
        version = parsed.get('v', '')
        return credentials.decrypt(EncryptedSecret(str(ciphertext), str(version)))

    @staticmethod
    def _header_refs(raw: str | None) -> dict[str, str]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        refs = parsed.get(HEADER_REFS_KEY)
        if not isinstance(refs, dict):
            return {}
        return {str(name): str(cid) for name, cid in refs.items()}

    @staticmethod
    def _ref_for(refs: dict[str, str], name: str) -> str | None:
        for existing, cid in refs.items():
            if existing.lower() == name.lower():
                return cid
        return None

    @staticmethod
    def _legacy_value(legacy: dict[str, str], name: str) -> str | None:
        for existing, value in legacy.items():
            if existing.lower() == name.lower():
                return value
        return None

    @staticmethod
    def _is_masked(plaintext: str | None) -> bool:
        parsed = parse_headers(plaintext)
        return bool(parsed) and all(value == MASK for value in parsed.values())

    def _masked(self, raw: str | None) -> str | None:
        """Return the header JSON with every value replaced by the mask, for responses."""
        refs = self._header_refs(raw)
        if refs:
            return json.dumps({name: MASK for name in refs}, ensure_ascii=False)
        plaintext = self._open(raw)
        if not plaintext:
            return plaintext
        parsed = parse_headers(plaintext)
        if not parsed:
            return plaintext
        return json.dumps({key: MASK for key in parsed}, ensure_ascii=False)

    def _mask_node(self, node, *, in_env: bool = False):
        if is_credential_ref(node):
            return MASK
        if isinstance(node, dict):
            masked = {}
            for key, value in node.items():
                child_env = in_env or key == 'env'
                if in_env and _SECRET_ENV.search(str(key)) and not is_credential_ref(value):
                    masked[key] = MASK
                else:
                    masked[key] = self._mask_node(value, in_env=child_env)
            return masked
        if isinstance(node, list):
            return [self._mask_node(item, in_env=in_env) for item in node]
        return node

    def _mask_json(self, raw: str | None) -> str | None:
        if not raw:
            return raw
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        return json.dumps(self._mask_node(parsed), ensure_ascii=False)

    @staticmethod
    def _header_purpose(server_id: str, name: str) -> str:
        return f'mcp:{server_id}:header:{name.lower()}'

    @staticmethod
    def _env_purpose(server_id: str, name: str) -> str:
        return f'mcp:{server_id}:env:{name}'

    async def _save_secret(
        self, db: AsyncSession, principal: Principal, purpose: str, value: str,
    ) -> str:
        credentials = self._require_encryption()
        existing = await credentials.by_purpose(db, principal.organization_id, purpose)
        row = await credentials.save(
            db, principal, purpose=purpose, value=value,
            credential_id=existing.id if existing else None,
        )
        if row is None:
            raise PlatformError('MCP_CONFIG_INVALID', 'MCP 凭据保存失败', 500)
        return row.id

    async def _delete_credential(
        self, db: AsyncSession, principal: Principal, credential_id: str,
    ) -> None:
        row = await db.get(Credential, credential_id)
        if row is not None and row.organization_id == principal.organization_id:
            await db.delete(row)

    async def _purge_credentials(
        self, db: AsyncSession, principal: Principal, server_id: str,
    ) -> None:
        rows = await db.scalars(select(Credential).where(
            Credential.organization_id == principal.organization_id,
            Credential.purpose.like(f'mcp:{server_id}:%'),
        ))
        for row in rows:
            await db.delete(row)

    async def _purge_unreferenced(
        self, db: AsyncSession, principal: Principal, *, purpose_prefix: str, keep: set[str],
    ) -> None:
        rows = await db.scalars(select(Credential).where(
            Credential.organization_id == principal.organization_id,
            Credential.purpose.like(purpose_prefix),
        ))
        for row in rows:
            if row.id not in keep:
                await db.delete(row)

    async def _store_headers(
        self, db: AsyncSession, principal: Principal, row: McpServer, raw: str,
    ) -> None:
        """Persist header values as credentials; the row keeps only credential ids."""
        incoming = parse_headers(raw)
        existing_refs = self._header_refs(row.headers)
        if not incoming:
            for cid in existing_refs.values():
                await self._delete_credential(db, principal, cid)
            row.headers = '{}'
            return
        self._require_encryption()
        legacy: dict[str, str] = {}
        if any(value == MASK for value in incoming.values()) and not existing_refs:
            legacy = parse_headers(self._open(row.headers))

        stored: dict[str, str] = {}
        for name, value in incoming.items():
            if value == MASK:
                cid = self._ref_for(existing_refs, name)
                if cid is not None:
                    stored[name] = cid
                    continue
                original = self._legacy_value(legacy, name)
                if original is None:
                    raise PlatformError(
                        'MCP_CONFIG_INVALID', f'无法解析脱敏字段 {name} 的原值', 400,
                    )
                value = original
            stored[name] = await self._save_secret(
                db, principal, self._header_purpose(row.id, name), value,
            )

        for cid in existing_refs.values():
            if cid not in stored.values():
                await self._delete_credential(db, principal, cid)
        row.headers = (
            json.dumps({HEADER_REFS_KEY: stored}, ensure_ascii=False) if stored else '{}'
        )

    async def _store_mcp_json(
        self, db: AsyncSession, principal: Principal, row: McpServer, raw: str,
    ) -> None:
        """Move secret-looking ``env`` values into credentials and keep references."""
        if not raw:
            row.mcp_json = raw
            return
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson 不是合法的 JSON', 400) from exc
        if not isinstance(parsed, dict):
            raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson 必须是 JSON 对象', 400)
        keep: set[str] = set()
        converted = await self._convert_config(db, principal, row, parsed, keep)
        row.mcp_json = json.dumps(converted, ensure_ascii=False)
        await self._purge_unreferenced(
            db, principal, purpose_prefix=f'mcp:{row.id}:env:', keep=keep,
        )

    async def _convert_config(self, db, principal, row, node, keep: set[str]):
        if isinstance(node, dict):
            converted = {}
            for key, value in node.items():
                if key == 'env' and isinstance(value, dict):
                    converted[key] = await self._convert_env(
                        db, principal, row, value, keep,
                    )
                else:
                    converted[key] = await self._convert_config(
                        db, principal, row, value, keep,
                    )
            return converted
        if isinstance(node, list):
            return [await self._convert_config(db, principal, row, item, keep)
                    for item in node]
        return node

    async def _convert_env(self, db, principal, row, env: dict, keep: set[str]):
        converted = {}
        for name, value in env.items():
            if not isinstance(name, str):
                raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson env 必须是字符串键值', 400)
            if not _SECRET_ENV.search(name):
                converted[name] = value
                continue
            purpose = self._env_purpose(row.id, name)
            if is_credential_ref(value):
                cid = str(value[CREDENTIAL_REF_KEY])
                ref = await db.get(Credential, cid)
                if ref is None or ref.organization_id != principal.organization_id:
                    raise PlatformError(
                        'MCP_CONFIG_INVALID', f'mcpJson env {name} 引用的凭据不存在', 400,
                    )
                converted[name] = value
                keep.add(cid)
                continue
            if value == MASK:
                existing = await self.credentials.by_purpose(
                    db, principal.organization_id, purpose,
                ) if self._can_encrypt() else None
                if existing is None:
                    raise PlatformError(
                        'MCP_CONFIG_INVALID', f'无法解析脱敏字段 env {name} 的原值', 400,
                    )
                converted[name] = {CREDENTIAL_REF_KEY: existing.id}
                keep.add(existing.id)
                continue
            if isinstance(value, (dict, list)) or value is None:
                raise PlatformError(
                    'MCP_CONFIG_INVALID', f'mcpJson env {name} 的值无法安全识别', 400,
                )
            text_value = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            cid = await self._save_secret(db, principal, purpose, text_value)
            converted[name] = {CREDENTIAL_REF_KEY: cid}
            keep.add(cid)
        return converted

    async def _resolve_secret(
        self, db: AsyncSession, principal: Principal, credential_id: str, label: str,
    ) -> str:
        self._require_encryption()
        value = await self.credentials.read(db, principal.organization_id, credential_id)
        if value is None:
            raise PlatformError(
                'MCP_CONFIG_INVALID', f'{label} 引用的凭据不存在或不属于当前组织', 500,
            )
        return value

    async def _resolve_headers(
        self, db: AsyncSession, principal: Principal, row: McpServer,
    ) -> str | None:
        refs = self._header_refs(row.headers)
        if not refs:
            return self._open(row.headers)
        resolved = {}
        for name, cid in refs.items():
            resolved[name] = await self._resolve_secret(
                db, principal, cid, f'mcpJson header {name}',
            )
        return json.dumps(resolved, ensure_ascii=False)

    async def _expand_node(self, db, principal, node):
        if is_credential_ref(node):
            return await self._resolve_secret(
                db, principal, str(node[CREDENTIAL_REF_KEY]), 'mcpJson env',
            )
        if isinstance(node, dict):
            return {key: await self._expand_node(db, principal, value)
                    for key, value in node.items()}
        if isinstance(node, list):
            return [await self._expand_node(db, principal, item) for item in node]
        return node

    async def _resolve_mcp_json(
        self, db: AsyncSession, principal: Principal, row: McpServer,
    ) -> str | None:
        if not row.mcp_json:
            return row.mcp_json
        try:
            parsed = json.loads(row.mcp_json)
        except json.JSONDecodeError:
            return row.mcp_json
        resolved = await self._expand_node(db, principal, parsed)
        return json.dumps(resolved, ensure_ascii=False)

    async def _decrypted_view(
        self, db: AsyncSession, principal: Principal, row: McpServer,
    ) -> McpServer:
        """A transient copy carrying real secrets, for the run-time connector only."""
        view = McpServer(**{
            column.name: getattr(row, column.name) for column in row.__table__.columns
        })
        view.headers = await self._resolve_headers(db, principal, row)
        view.mcp_json = await self._resolve_mcp_json(db, principal, row)
        return view

    def dto(self, row: McpServer) -> McpDTO:
        return McpDTO(
            id=row.id,
            uuid=row.uuid,
            name=row.name,
            description=row.description,
            transport=row.transport,
            sse_url=row.sse_url,
            headers=self._masked(row.headers),
            mcp_json=self._mask_json(row.mcp_json),
            docker_image=row.docker_image,
            docker_host=row.docker_host,
            site_url=row.site_url,
            cover_url=row.cover_url,
            tags=row.tags,
            authorized=bool(row.authorized),
            timeout=row.timeout,
            creator=row.creator,
            updater=row.updater,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def list(self, db: AsyncSession, principal: Principal) -> list[McpServer]:
        rows = await db.scalars(select(McpServer).where(
            McpServer.organization_id == principal.organization_id,
        ).order_by(McpServer.create_time.desc(), McpServer.id))
        return list(rows)

    async def load(
        self, db: AsyncSession, principal: Principal, server_id: str,
    ) -> McpServer:
        row = await db.scalar(select(McpServer).where(
            McpServer.id == server_id,
            McpServer.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', 'MCP 服务不存在', 404)
        return row

    def _validated(self, body: McpInput, current: McpServer | None) -> dict:
        values = body.model_dump(exclude_unset=True, by_alias=False)
        name = values.get('name', current.name if current else None)
        if not name or not str(name).strip():
            raise PlatformError('COMMON_400', 'name 不能为空', 400)
        values['name'] = str(name).strip()

        transport = values.get(
            'transport', current.transport if current else DEFAULT_TRANSPORT,
        )
        transport = str(transport or DEFAULT_TRANSPORT).strip().upper()
        if transport not in TRANSPORTS:
            raise PlatformError('MCP_CONFIG_INVALID', f'不支持的 MCP 传输类型：{transport}', 400)
        values['transport'] = transport

        for field in ('headers', 'mcp_json'):
            if field in values and values[field] is not None:
                values[field] = _text_object(values[field], field)
        if 'tags' in values and values['tags'] is not None:
            values['tags'] = _tags_text(values['tags'])

        for field in ('sse_url', 'docker_host'):
            if values.get(field):
                schemes = ('http', 'https') if field == 'sse_url' else ('tcp', 'ssh')
                label = 'sseUrl' if field == 'sse_url' else 'dockerHost'
                values[field] = validate_url(values[field], schemes=schemes, label=label)
        if values.get('docker_image'):
            values['docker_image'] = _validate_image(values['docker_image'])

        endpoint = values.get('sse_url', current.sse_url if current else None)
        if transport in ('HTTP', 'SSE') and not str(endpoint or '').strip():
            raise PlatformError('MCP_CONFIG_INVALID', '网络模式必须配置服务端点地址', 400)
        if transport in ('STDIO', 'DOCKER') and not str(
            values.get('docker_image', current.docker_image if current else None) or ''
        ).strip():
            raise PlatformError('MCP_CONFIG_INVALID', 'STDIO 模式必须配置 Docker 镜像', 400)
        return values

    async def create(
        self, db: AsyncSession, principal: Principal, body: McpInput,
    ) -> McpServer:
        values = self._validated(body, None)
        headers = values.pop('headers', None)
        config = values.pop('mcp_json', None)
        if headers is not None and parse_headers(headers):
            self._require_encryption()
        now = now_ms()
        row = McpServer(
            organization_id=principal.organization_id,
            creator=principal.subject_id,
            updater=principal.subject_id,
            create_time=now,
            update_time=now,
        )
        for key, value in values.items():
            setattr(row, key, value)
        db.add(row)
        await db.flush()
        if headers is not None:
            await self._store_headers(db, principal, row, headers)
        if config is not None:
            await self._store_mcp_json(db, principal, row, config)
        await db.flush()
        return row

    async def update(
        self, db: AsyncSession, principal: Principal, server_id: str, body: McpInput,
    ) -> McpServer:
        row = await self.load(db, principal, server_id)
        values = self._validated(body, row)
        headers = values.pop('headers', None)
        config = values.pop('mcp_json', None)
        for key, value in values.items():
            setattr(row, key, value)
        row.updater = principal.subject_id
        row.update_time = now_ms()
        await db.flush()
        if headers is not None:
            if not (self._is_masked(headers) and row.headers is not None):
                await self._store_headers(db, principal, row, headers)
            # An all-masked echo keeps the stored credentials untouched.
        if config is not None:
            await self._store_mcp_json(db, principal, row, config)
        await db.flush()
        return row

    async def delete(
        self, db: AsyncSession, principal: Principal, server_id: str,
    ) -> bool:
        row = await self.load(db, principal, server_id)
        row_id = row.id
        await db.delete(row)
        await db.flush()
        await self._purge_credentials(db, principal, row_id)
        return True

    async def for_run(
        self, db: AsyncSession, principal: Principal, server_ids: list[str],
    ) -> list[McpServer]:
        """Resolve configured servers for a run; disabled ones are skipped, not fatal."""
        servers: list[McpServer] = []
        for server_id in dict.fromkeys(server_ids):
            row = await db.scalar(select(McpServer).where(
                McpServer.id == server_id,
                McpServer.organization_id == principal.organization_id,
            ))
            if row is None:
                raise PlatformError('AGENT_MCP_NOT_FOUND', 'MCP 服务不存在', 400)
            if not row.authorized:
                continue
            servers.append(await self._decrypted_view(db, principal, row))
        return servers