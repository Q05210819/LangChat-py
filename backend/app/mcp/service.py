"""MCP configuration CRUD and run-time resolution.

Rows are organization-scoped. Any authenticated member may read the catalog (agents bind
servers by id), while create/update/delete require ``aigc:mcp:list``. Runtime resolution
re-reads the row on every run, so a rotated header or changed endpoint can never be served
from a previous run's connection.
"""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import now_ms
from app.auth.principal import Principal
from app.mcp.entities import McpServer
from app.mcp.schemas import TRANSPORTS, McpDTO, McpInput

DEFAULT_TRANSPORT = 'HTTP'
MASK = '***'
ENVELOPE_KEY = '__mcp_headers_v1__'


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


class McpService:
    def __init__(self, credentials: CredentialService | None = None) -> None:
        # When an encryption master key is configured, ``headers`` are sealed at rest with
        # :class:`CredentialService` (Fernet). Without a key the column keeps plaintext so
        # existing deployments keep working; responses are still masked either way.
        self.credentials = credentials

    def _can_encrypt(self) -> bool:
        return self.credentials is not None and self.credentials.cipher is not None

    def _seal(self, plaintext: str | None) -> str | None:
        """Wrap configured header JSON in an encrypted envelope for storage at rest."""
        if not plaintext:
            return plaintext
        if not parse_headers(plaintext):
            # Nothing secret (``{}``/empty); keep as-is so listing stays readable.
            return plaintext
        if not self._can_encrypt():
            return plaintext
        secret = self.credentials.encrypt(plaintext)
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
        if not self._can_encrypt():
            raise PlatformError(
                'MCP_CONFIG_INVALID', '缺少加密主密钥，无法读取 MCP 凭据', 500,
            )
        ciphertext = parsed.get(ENVELOPE_KEY)
        version = parsed.get('v', '')
        return self.credentials.decrypt(EncryptedSecret(str(ciphertext), str(version)))

    @staticmethod
    def _is_masked(plaintext: str | None) -> bool:
        parsed = parse_headers(plaintext)
        return bool(parsed) and all(value == MASK for value in parsed.values())

    def _masked(self, raw: str | None) -> str | None:
        """Return the header JSON with every value replaced by the mask, for responses."""
        plaintext = self._open(raw)
        if not plaintext:
            return plaintext
        parsed = parse_headers(plaintext)
        if not parsed:
            return plaintext
        return json.dumps({key: MASK for key in parsed}, ensure_ascii=False)

    def _decrypted_view(self, row: McpServer) -> McpServer:
        """A transient copy carrying the real headers, for the run-time connector only."""
        view = McpServer(**{
            column.name: getattr(row, column.name) for column in row.__table__.columns
        })
        view.headers = self._open(row.headers)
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
            mcp_json=row.mcp_json,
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
        if values.get('headers') is not None:
            values['headers'] = self._seal(values['headers'])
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
        return row

    async def update(
        self, db: AsyncSession, principal: Principal, server_id: str, body: McpInput,
    ) -> McpServer:
        row = await self.load(db, principal, server_id)
        values = self._validated(body, row)
        if values.get('headers') is not None:
            if self._is_masked(values['headers']) and row.headers is not None:
                # The client echoed the masked value back; keep the stored secret.
                values.pop('headers')
            else:
                values['headers'] = self._seal(values['headers'])
        for key, value in values.items():
            setattr(row, key, value)
        row.updater = principal.subject_id
        row.update_time = now_ms()
        await db.flush()
        return row

    async def delete(
        self, db: AsyncSession, principal: Principal, server_id: str,
    ) -> bool:
        row = await self.load(db, principal, server_id)
        await db.delete(row)
        await db.flush()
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
            servers.append(self._decrypted_view(row))
        return servers
