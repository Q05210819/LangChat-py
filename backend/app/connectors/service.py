"""Connector management and connector-backed tool execution.

Connectors (OpenAPI operation allowlists, custom HTTP tools, A2A peers) are stored as
canonical snapshots. Every execution path goes through
:class:`app.tools.context.ToolExecutionContext`: the resource is re-authorized, the
operation is re-checked for enablement/approval, and only then does an SSRF-guarded
request leave the process. Credentials are resolved through the purpose-scoped
:class:`app.auth.credentials.CredentialService` and never appear in errors, events or
returned text.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import quote, urlsplit

import jsonschema
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.a2a.card import validate_allowed_skills
from app.a2a.client import A2AClient
from app.a2a.entities import A2APeer
from app.api.errors import PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.data_scope import visible_predicate
from app.auth.entities import Credential, UserDepartment, now_ms
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.connectors.entities import CustomTool, OpenApiConnector, OpenApiOperation
from app.connectors.openapi import (
    TOOL_NAME_RE,
    ParsedOperation,
    canonical_json,
    parse_operations,
    request_layout,
    spec_hash,
    validate_base_url,
    validate_url,
)
from app.connectors.schemas import (
    A2APeerDTO,
    A2APeerInput,
    A2ASkillDTO,
    ConnectorTestResult,
    CustomToolDTO,
    CustomToolInput,
    DiscoveryResult,
    OpenApiConnectorDTO,
    OpenApiConnectorInput,
    OpenApiOperationDTO,
    OpenApiOperationUpdate,
    OperationDiff,
)
from app.db import Database
from app.models.types import ToolSpec
from app.settings import Settings
from app.tools.context import NOT_REQUIRED, ToolExecutionContext
from app.tools.outbound import ALLOWED_CREDENTIAL_HEADERS, OutboundClient
from app.tools.types import ToolDefinition

TOOL_REF_RE = re.compile(r'^(openapi|custom|a2a):([0-9a-f]{8,50})(?::([A-Za-z0-9_.-]{1,120}))?$')
_NAME_RE = re.compile(r'[^A-Za-z0-9_]+')
_SLUG_RE = re.compile(r'_+')
CREDENTIAL_PURPOSE_PREFIX = 'connector:'
READ_HTTP_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})


def credential_purpose(resource_id: str) -> str:
    return f'{CREDENTIAL_PURPOSE_PREFIX}{resource_id}'


def _user(principal: Principal) -> str:
    if principal.kind != 'USER' or not principal.user_id:
        raise PlatformError('AUTH_403', '无权限访问', 403)
    return principal.user_id


def _bad(message: str):
    raise PlatformError('COMMON_400', message)


def _slug(value: str) -> str:
    slug = _SLUG_RE.sub('_', _NAME_RE.sub('_', (value or '').strip())).strip('_')
    if not slug:
        slug = 'op'
    if not (slug[0].isalpha() or slug[0] == '_'):
        slug = f'op_{slug}'
    return slug


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:10]


def custom_tool_name(name: str) -> str:
    return f'custom__{_slug(name)[:46]}__{_digest(name)}'


def a2a_skill_tool_name(peer_id: str, skill_id: str) -> str:
    return f'a2a__{_slug(skill_id)[:49]}__{_digest(f"{peer_id}:{skill_id}")}'


def parse_tool_ref(reference: str) -> tuple[str, str, str | None]:
    match = TOOL_REF_RE.match((reference or '').strip())
    if match is None:
        raise PlatformError('CONNECTOR_TOOL_REF_INVALID', 'toolRef 不合法', 400)
    return match.group(1), match.group(2), match.group(3)


def _query_value(value: Any) -> Any:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


_SECRET_NAME_RE = re.compile(
    r'(api[_-]?key|client[_-]?secret|secret|password|passwd|token|credential'
    r'|authorization|^auth$)',
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r'(\bsk-[A-Za-z0-9]{16,}\b'
    r'|\bBearer\s+[A-Za-z0-9._-]{10,}'
    r'|(api[_-]?key|secret|password|token)\s*[=:]\s*\S+)',
    re.IGNORECASE,
)
# OpenAPI security scheme fields that carry a literal secret. These belong in the
# write-only ``credential`` field / credential store, never in the stored spec snapshot.
_SPEC_SECRET_FIELDS = ('clientSecret', 'apiKeyValue', 'token')

_SECRET_IN_SPEC = (
    '规格中含有明文密钥；请改用 credential/header_credentials 保存凭据，'
    '不要在 securitySchemes 中内嵌 clientSecret/apiKeyValue/token 或在参数 default 中写入密钥'
)


def _spec_has_secret(spec: dict) -> bool:
    if not isinstance(spec, dict):
        return False
    components = spec.get('components')
    schemes = components.get('securitySchemes') if isinstance(components, dict) else None
    if not isinstance(schemes, dict):
        return False
    for scheme in schemes.values():
        if not isinstance(scheme, dict):
            continue
        for name in _SPEC_SECRET_FIELDS:
            value = scheme.get(name)
            if isinstance(value, str) and value.strip():
                return True
    return False


def _is_credential_ref(value: Any) -> bool:
    """Mirror of ``app.mcp.service.is_credential_ref`` (shared ``$credential`` wire format)."""
    return isinstance(value, dict) and set(value) == {'$credential'}


def _schema_has_secret_default(schema: Any, *, property_name: str | None = None) -> bool:
    if isinstance(schema, dict):
        default = schema.get('default')
        # A credential reference is the safe replacement for a plaintext default; a second
        # cleanup run must not report it again (or reject an otherwise valid update).
        if default not in (None, '', {}, []) and not _is_credential_ref(default):
            text = default if isinstance(default, str) else json.dumps(default, ensure_ascii=False)
            if _SECRET_VALUE_RE.search(text):
                return True
            if property_name is not None and _SECRET_NAME_RE.search(property_name):
                return True
        properties = schema.get('properties')
        if isinstance(properties, dict):
            for name, child in properties.items():
                if _schema_has_secret_default(child, property_name=str(name)):
                    return True
        for key in ('items', 'additionalProperties', 'allOf', 'anyOf', 'oneOf', 'not'):
            if _schema_has_secret_default(schema.get(key), property_name=property_name):
                return True
    elif isinstance(schema, list):
        return any(_schema_has_secret_default(item, property_name=property_name)
                   for item in schema)
    return False


def _reject_plaintext_secret(spec: dict | None = None, schema: dict | None = None) -> None:
    if (spec is not None and _spec_has_secret(spec)) or (
        schema is not None and _schema_has_secret_default(schema)
    ):
        raise PlatformError('SECRET_IN_SPEC', _SECRET_IN_SPEC, 400)


class ConnectorService:
    def __init__(
        self, settings: Settings, database: Database, *,
        outbound: OutboundClient | None = None,
        client_factory=None, resolver=None, a2a_client: A2AClient | None = None,
    ):
        self.settings = settings
        self.database = database
        self.outbound = outbound or OutboundClient(
            settings, client_factory=client_factory, resolver=resolver,
        )
        self.credentials = CredentialService(settings)
        self.a2a = a2a_client or A2AClient(settings, self.outbound)

    # -- helpers ----------------------------------------------------------------------

    @staticmethod
    def _decode(raw: str | None, fallback: Any) -> Any:
        try:
            parsed = json.loads(raw or json.dumps(fallback))
        except json.JSONDecodeError:
            return fallback
        return parsed if isinstance(parsed, type(fallback)) else fallback

    async def _validate_credential(
        self, db: AsyncSession, principal: Principal, resource_id: str,
        credential_id: str | None,
    ) -> None:
        if not credential_id:
            return
        row = await db.get(Credential, credential_id)
        if row is None or row.organization_id != principal.organization_id:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        if row.purpose != credential_purpose(resource_id):
            raise PlatformError('CONNECTOR_CREDENTIAL_PURPOSE', '凭据用途不匹配', 403)

    async def _resolve_credential(
        self, db: AsyncSession, principal: Principal, credential_id: str | None,
    ) -> str | None:
        if not credential_id:
            return None
        row = await db.get(Credential, credential_id)
        if row is None or row.organization_id != principal.organization_id:
            raise PlatformError('CONNECTOR_CREDENTIAL_MISSING', '连接器凭据不可用', 403)
        try:
            return self.credentials.decrypt(EncryptedSecret(row.ciphertext, row.key_version))
        except ValueError as exc:
            # Deliberately vague: never echo ciphertext, key material or token fragments.
            raise PlatformError('CONNECTOR_CREDENTIAL_INVALID', '连接器凭据不可用', 500) from exc

    async def _revoke_credential(
        self, db: AsyncSession, principal: Principal, resource_id: str,
        credential_id: str | None,
    ) -> None:
        if not credential_id:
            return
        row = await db.get(Credential, credential_id)
        if row is None or row.organization_id != principal.organization_id:
            return
        if row.purpose != credential_purpose(resource_id):
            return
        await db.delete(row)
        await db.flush()

    async def _save_credential(
        self, db: AsyncSession, principal: Principal, resource_id: str,
        value: str, credential_id: str | None = None,
    ) -> str | None:
        """Encrypt a write-only secret under the resource's purpose; return its id."""
        try:
            row = await self.credentials.save(
                db, principal, purpose=credential_purpose(resource_id),
                credential_id=credential_id, value=value,
            )
        except ValueError as exc:
            raise PlatformError(
                'CONNECTOR_CREDENTIAL_UNAVAILABLE', '连接器凭据加密不可用', 500,
            ) from exc
        return row.id if row is not None else None

    async def _primary_department(self, db: AsyncSession, user_id: str) -> str | None:
        return await db.scalar(select(UserDepartment.department_id).where(
            UserDepartment.user_id == user_id,
            UserDepartment.is_primary.is_(True),
        ))

    async def _list_scoped(self, db, principal, model, kind: str):
        predicate = await visible_predicate(db, model, principal, 'read', kind=kind)
        return list(await db.scalars(select(model).where(
            model.organization_id == principal.organization_id, predicate,
        ).order_by(model.create_time.desc(), model.id)))

    # -- OpenAPI connectors -----------------------------------------------------------

    @staticmethod
    def operation_dto(row: OpenApiOperation) -> OpenApiOperationDTO:
        return OpenApiOperationDTO(
            id=row.id, connector_id=row.connector_id,
            operation_key=row.operation_key, operation_id=row.operation_id,
            http_method=row.http_method, path=row.path, tool_name=row.tool_name,
            schema_hash=row.schema_hash,
            input_schema=json.loads(row.input_schema_json or '{}'),
            enabled=bool(row.enabled), side_effect_class=row.side_effect_class,
            approval_required=bool(row.approval_required),
            creator=row.creator, updater=row.updater,
            create_time=row.create_time, update_time=row.update_time,
        )

    async def connector_dto(
        self, db: AsyncSession, row: OpenApiConnector, *, with_operations: bool = True,
    ) -> OpenApiConnectorDTO:
        operations: list[OpenApiOperationDTO] = []
        if with_operations:
            operations = [
                self.operation_dto(item) for item in await self._operation_rows(db, row.id)
            ]
        return OpenApiConnectorDTO(
            id=row.id, name=row.name, base_url=row.base_url,
            spec=self._decode(row.spec_json, {}), spec_hash=row.spec_hash,
            credential_id=row.credential_id, timeout_seconds=row.timeout_seconds,
            enabled=bool(row.enabled), status=row.status, operations=operations,
            creator=row.creator, updater=row.updater,
            create_time=row.create_time, update_time=row.update_time,
        )

    async def _scoped_connector(
        self, db: AsyncSession, principal: Principal, connector_id: str,
    ) -> OpenApiConnector | None:
        return await db.scalar(select(OpenApiConnector).where(
            OpenApiConnector.id == connector_id,
            OpenApiConnector.organization_id == principal.organization_id,
        ))

    async def load_visible(
        self, db: AsyncSession, principal: Principal, connector_id: str,
    ) -> OpenApiConnector:
        row = await self._scoped_connector(db, principal, connector_id)
        if row is None:
            raise PlatformError('CONNECTOR_NOT_FOUND', '连接器不存在', 404)
        await authorize(db, principal, 'read', ResourceRef('openapi_connector', row.id))
        return row

    async def load_owned(
        self, db: AsyncSession, principal: Principal, connector_id: str,
    ) -> OpenApiConnector:
        row = await self._scoped_connector(db, principal, connector_id)
        if row is None:
            raise PlatformError('CONNECTOR_NOT_FOUND', '连接器不存在', 404)
        await authorize(db, principal, 'update', ResourceRef('openapi_connector', row.id))
        return row

    async def _operation_rows(
        self, db: AsyncSession, connector_id: str,
    ) -> list[OpenApiOperation]:
        return list(await db.scalars(select(OpenApiOperation).where(
            OpenApiOperation.connector_id == connector_id,
        ).order_by(OpenApiOperation.operation_key)))

    async def list_connectors(
        self, db: AsyncSession, principal: Principal,
    ) -> list[OpenApiConnectorDTO]:
        rows = await self._list_scoped(db, principal, OpenApiConnector, 'openapi_connector')
        return [await self.connector_dto(db, row, with_operations=False) for row in rows]

    async def get_connector(
        self, db: AsyncSession, principal: Principal, connector_id: str,
    ) -> OpenApiConnectorDTO:
        return await self.connector_dto(db, await self.load_visible(db, principal, connector_id))

    async def create_connector(
        self, db: AsyncSession, principal: Principal, body: OpenApiConnectorInput,
    ) -> OpenApiConnector:
        owner_id = _user(principal)
        if body.credential and body.credential_id:
            _bad('credential 与 credentialId 不能同时提供')
        base_url = validate_base_url(body.base_url)
        _reject_plaintext_secret(spec=body.spec)
        explicit = body.operation_names or {}
        parsed = parse_operations(body.spec, explicit)
        unknown = set(explicit) - {item.operation_key for item in parsed}
        if unknown:
            _bad(f'未知 operation: {", ".join(sorted(unknown))}')
        now = now_ms()
        row = OpenApiConnector(
            organization_id=principal.organization_id, owner_id=owner_id,
            department_id=await self._primary_department(db, owner_id),
            name=body.name.strip(), base_url=base_url,
            spec_json=canonical_json(body.spec), spec_hash=spec_hash(body.spec),
            credential_id=body.credential_id,
            timeout_seconds=body.timeout_seconds or 30,
            enabled=bool(body.enabled), status=(body.status or 'ACTIVE'),
            creator=principal.subject_id, updater=principal.subject_id,
            create_time=now, update_time=now,
        )
        db.add(row)
        await db.flush()
        if body.credential:
            # The purpose is derived from the freshly flushed row id, so a write-only
            # value can be stored without an out-of-band credential-creation endpoint.
            row.credential_id = await self._save_credential(
                db, principal, row.id, body.credential,
            )
        await self._validate_credential(db, principal, row.id, row.credential_id)
        await self._import_operations(db, principal, row, parsed)
        return row

    async def _import_operations(
        self, db: AsyncSession, principal: Principal, row: OpenApiConnector,
        parsed: list[ParsedOperation],
    ) -> list[OpenApiOperation]:
        """Insert newly discovered operations disabled; nothing is auto-enabled."""
        created: list[OpenApiOperation] = []
        names: set[str] = set()
        for item in parsed:
            if item.tool_name in names:
                raise PlatformError(
                    'CONNECTOR_TOOL_NAME_CONFLICT',
                    f'工具名冲突：{item.tool_name}；请显式改名后重试', 409,
                )
            names.add(item.tool_name)
            operation = OpenApiOperation(
                organization_id=row.organization_id,
                connector_id=row.id,
                operation_key=item.operation_key, operation_id=item.operation_id,
                http_method=item.http_method, path=item.path,
                tool_name=item.tool_name, schema_hash=item.schema_hash,
                input_schema_json=canonical_json(item.input_schema),
                enabled=False, side_effect_class=item.side_effect_class,
                approval_required=item.side_effect_class == 'WRITE',
                creator=principal.subject_id, updater=principal.subject_id,
                create_time=now_ms(), update_time=now_ms(),
            )
            db.add(operation)
            created.append(operation)
        await db.flush()
        return created

    async def delete_connector(
        self, db: AsyncSession, principal: Principal, connector_id: str,
    ) -> bool:
        row = await self.load_owned(db, principal, connector_id)
        credential_id = row.credential_id
        for operation in await self._operation_rows(db, row.id):
            await db.delete(operation)
        # Flush the children first so the FK cascade cannot race the batched deletes.
        await db.flush()
        await db.delete(row)
        await db.flush()
        # A deleted connector can never resolve its secret again.
        await self._revoke_credential(db, principal, row.id, credential_id)
        return True

    async def discover(
        self, db: AsyncSession, principal: Principal, connector_id: str,
    ) -> DiscoveryResult:
        """Re-parse the stored snapshot and apply a safe diff.

        New and changed operations stay disabled, so discovery can never auto-widen the
        allowlist; an operator confirms each operation via :meth:`update_operation`.
        """
        row = await self.load_owned(db, principal, connector_id)
        parsed = parse_operations(row.spec_json)
        existing = await self._operation_rows(db, row.id)
        by_key = {item.operation_key: item for item in existing}
        diff = OperationDiff()
        new_items: list[ParsedOperation] = []
        for item in parsed:
            current = by_key.pop(item.operation_key, None)
            if current is None:
                new_items.append(item)
                continue
            changed = current.schema_hash != item.schema_hash
            current.operation_id = item.operation_id
            current.http_method = item.http_method
            current.path = item.path
            current.schema_hash = item.schema_hash
            current.input_schema_json = canonical_json(item.input_schema)
            current.side_effect_class = item.side_effect_class
            if item.side_effect_class == 'WRITE':
                current.approval_required = True
            if changed:
                # A remote schema change disables the operation until re-confirmed.
                current.enabled = False
                current.updater = principal.subject_id
                current.update_time = now_ms()
                diff.changed.append(self.operation_dto(current))
            else:
                diff.unchanged.append(self.operation_dto(current))
        reserved = {item.tool_name for item in by_key.values()}
        for item in new_items:
            if item.tool_name in reserved:
                raise PlatformError(
                    'CONNECTOR_TOOL_NAME_CONFLICT',
                    f'工具名冲突：{item.tool_name}；请显式改名后重试', 409,
                )
        if new_items:
            created = await self._import_operations(db, principal, row, new_items)
            diff.added = [self.operation_dto(item) for item in created]
        for removed in by_key.values():
            await db.delete(removed)
            diff.removed.append(self.operation_dto(removed))
        await db.flush()
        row.updater = principal.subject_id
        row.update_time = now_ms()
        await db.flush()
        return DiscoveryResult(
            connector_id=row.id, spec_hash=row.spec_hash, diff=diff,
            operations=[
                self.operation_dto(item) for item in await self._operation_rows(db, row.id)
            ],
        )

    async def update_operation(
        self, db: AsyncSession, principal: Principal, connector_id: str,
        operation_key: str, body: OpenApiOperationUpdate,
    ) -> OpenApiOperation:
        row = await self.load_owned(db, principal, connector_id)
        operation = await db.scalar(select(OpenApiOperation).where(
            OpenApiOperation.connector_id == row.id,
            OpenApiOperation.operation_key == operation_key,
        ))
        if operation is None:
            raise PlatformError('CONNECTOR_OPERATION_NOT_FOUND', 'operation 不存在', 404)
        if body.side_effect_class is not None:
            operation.side_effect_class = body.side_effect_class
            if body.side_effect_class == 'WRITE':
                operation.approval_required = True
        if body.tool_name is not None:
            name = body.tool_name.strip()
            if not TOOL_NAME_RE.match(name):
                raise PlatformError(
                    'CONNECTOR_TOOL_NAME_INVALID',
                    '工具名不合法（需匹配 [A-Za-z_][A-Za-z0-9_-]{0,63}）', 400,
                )
            conflict = await db.scalar(select(OpenApiOperation.id).where(
                OpenApiOperation.connector_id == row.id,
                OpenApiOperation.id != operation.id,
                OpenApiOperation.tool_name == name,
            ))
            if conflict:
                raise PlatformError(
                    'CONNECTOR_TOOL_NAME_CONFLICT',
                    f'工具名冲突：{name}；请显式改名后重试', 409,
                )
            operation.tool_name = name
        if body.approval_required is not None:
            if operation.side_effect_class == 'WRITE' and body.approval_required is False:
                raise PlatformError(
                    'CONNECTOR_APPROVAL_REQUIRED', 'WRITE operation 必须保留显式审批', 400,
                )
            operation.approval_required = bool(body.approval_required)
        if body.enabled is not None:
            enabled = bool(body.enabled)
            if enabled and operation.side_effect_class == 'WRITE' and not operation.approval_required:
                raise PlatformError(
                    'CONNECTOR_APPROVAL_REQUIRED', 'WRITE operation 未获审批时不能启用', 400,
                )
            operation.enabled = enabled
        operation.updater = principal.subject_id
        operation.update_time = now_ms()
        await db.flush()
        return operation

    async def test_connector(
        self, db: AsyncSession, principal: Principal, connector_id: str,
        operation_id: str | None = None,
    ) -> ConnectorTestResult:
        row = await self.load_visible(db, principal, connector_id)
        credential = await self._resolve_credential(db, principal, row.credential_id)
        headers = {'Authorization': f'Bearer {credential}'} if credential else {}
        started = now_ms()
        if operation_id:
            operation = await db.scalar(select(OpenApiOperation).where(
                OpenApiOperation.connector_id == row.id,
                (OpenApiOperation.operation_id == operation_id)
                | (OpenApiOperation.operation_key == operation_id),
            ))
            if operation is None:
                raise PlatformError('CONNECTOR_OPERATION_NOT_FOUND', 'operation 不存在', 404)
            if operation.side_effect_class != 'READ':
                raise PlatformError('CONNECTOR_TEST_READ_ONLY', '测试只支持 READ operation', 400)
            layout = request_layout(row.spec_json, operation.operation_key)
            path = operation.path
            for name in layout.path_params:
                path = path.replace(f'{{{name}}}', 'test')
            response = await self.outbound.request(
                operation.http_method, f'{row.base_url}{path}', headers=headers,
                timeout_seconds=row.timeout_seconds,
            )
        else:
            response = await self.outbound.request(
                'GET', row.base_url, headers=headers, timeout_seconds=row.timeout_seconds,
            )
        return ConnectorTestResult(
            ok=True, status_code=response.status_code,
            elapsed_ms=now_ms() - started, body_preview=(response.text or '')[:200],
        )

    # -- custom tools ----------------------------------------------------------------

    @staticmethod
    async def custom_dto(db: AsyncSession, row: CustomTool) -> CustomToolDTO:
        return CustomToolDTO(
            id=row.id, name=row.name, description=row.description,
            http_method=row.http_method, url_template=row.url_template,
            parameters=json.loads(row.parameters_json or '{}'),
            header_credential_refs=json.loads(row.header_credential_refs_json or '{}'),
            timeout_seconds=row.timeout_seconds,
            approval_required=bool(row.approval_required),
            enabled=bool(row.enabled), tool_name=custom_tool_name(row.name),
            creator=row.creator, updater=row.updater,
            create_time=row.create_time, update_time=row.update_time,
        )

    async def _scoped_custom(
        self, db: AsyncSession, principal: Principal, tool_id: str,
    ) -> CustomTool | None:
        return await db.scalar(select(CustomTool).where(
            CustomTool.id == tool_id,
            CustomTool.organization_id == principal.organization_id,
        ))

    async def load_custom_visible(
        self, db: AsyncSession, principal: Principal, tool_id: str,
    ) -> CustomTool:
        row = await self._scoped_custom(db, principal, tool_id)
        if row is None:
            raise PlatformError('CONNECTOR_NOT_FOUND', '自定义工具不存在', 404)
        await authorize(db, principal, 'read', ResourceRef('custom_tool', row.id))
        return row

    async def load_custom_owned(
        self, db: AsyncSession, principal: Principal, tool_id: str,
    ) -> CustomTool:
        row = await self._scoped_custom(db, principal, tool_id)
        if row is None:
            raise PlatformError('CONNECTOR_NOT_FOUND', '自定义工具不存在', 404)
        await authorize(db, principal, 'update', ResourceRef('custom_tool', row.id))
        return row

    async def list_custom_tools(
        self, db: AsyncSession, principal: Principal,
    ) -> list[CustomToolDTO]:
        rows = await self._list_scoped(db, principal, CustomTool, 'custom_tool')
        return [await self.custom_dto(db, row) for row in rows]

    async def get_custom_tool(
        self, db: AsyncSession, principal: Principal, tool_id: str,
    ) -> CustomToolDTO:
        return await self.custom_dto(db, await self.load_custom_visible(db, principal, tool_id))

    def _validate_custom(self, body: CustomToolInput) -> None:
        if body.http_method not in ('GET', 'HEAD', 'OPTIONS', 'POST', 'PUT', 'PATCH', 'DELETE'):
            _bad(f'不支持的 HTTP 方法 {body.http_method}')
        try:
            jsonschema.Draft202012Validator.check_schema(body.parameters)
        except jsonschema.SchemaError as exc:
            raise PlatformError(
                'CONNECTOR_SPEC_INVALID', f'参数 schema 不合法：{exc.message}', 400,
            ) from exc
        if body.parameters.get('type') != 'object':
            _bad('parameters 必须是对象 schema')
        _reject_plaintext_secret(schema=body.parameters)
        try:
            parsed = urlsplit(body.url_template.strip())
        except ValueError as exc:
            raise PlatformError('CONNECTOR_URL_INVALID', 'urlTemplate 不是合法 URL', 400) from exc
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise PlatformError('CONNECTOR_URL_INVALID', 'urlTemplate 必须是 http(s) 绝对地址', 400)
        if parsed.username or parsed.password:
            raise PlatformError('CONNECTOR_URL_INVALID', 'urlTemplate 不能包含内嵌凭据', 400)
        if parsed.fragment:
            raise PlatformError('CONNECTOR_URL_INVALID', 'urlTemplate 不能包含 fragment', 400)
        if '{' in parsed.netloc:
            raise PlatformError('CONNECTOR_URL_INVALID', 'urlTemplate 主机名不能包含占位符', 400)
        for header in list(body.header_credential_refs or {}) + list(
            body.header_credentials or {}
        ):
            name = header.strip()
            if not name or name.lower() not in ALLOWED_CREDENTIAL_HEADERS:
                raise PlatformError(
                    'CONNECTOR_HEADER_NOT_ALLOWED',
                    f'凭据 header 不在允许列表中：{name or "(空)"}', 400,
                )
        for header, credential_id in (body.header_credential_refs or {}).items():
            if not isinstance(credential_id, str) or not credential_id:
                _bad(f'header {header.strip()} 必须引用一个凭据')
        for header, value in (body.header_credentials or {}).items():
            if not isinstance(value, str) or not value:
                _bad(f'header {header.strip()} 的凭据值不能为空')

    async def create_custom_tool(
        self, db: AsyncSession, principal: Principal, body: CustomToolInput,
    ) -> CustomTool:
        owner_id = _user(principal)
        self._validate_custom(body)
        now = now_ms()
        row = CustomTool(
            organization_id=principal.organization_id, owner_id=owner_id,
            department_id=await self._primary_department(db, owner_id),
            name=body.name.strip(), description=body.description,
            http_method=body.http_method, url_template=body.url_template.strip(),
            parameters_json=canonical_json(body.parameters),
            header_credential_refs_json=canonical_json(body.header_credential_refs or {}),
            timeout_seconds=body.timeout_seconds or 30,
            approval_required=bool(body.approval_required), enabled=bool(body.enabled),
            creator=principal.subject_id, updater=principal.subject_id,
            create_time=now, update_time=now,
        )
        db.add(row)
        await db.flush()
        await self._apply_header_credentials(db, principal, row, body)
        await self._validate_custom_credentials(db, principal, row)
        return row

    async def _apply_header_credentials(
        self, db: AsyncSession, principal: Principal, row: CustomTool,
        body: CustomToolInput, *, revoke_stale: bool = False,
    ) -> None:
        """Merge write-only header values into ``{headerName: credentialId}`` refs."""
        refs = {name.strip(): cid for name, cid in (body.header_credential_refs or {}).items()}
        previous = (
            set(json.loads(row.header_credential_refs_json or '{}').values())
            if revoke_stale else set()
        )
        for header, value in (body.header_credentials or {}).items():
            refs[header.strip()] = await self._save_credential(db, principal, row.id, value)
        row.header_credential_refs_json = canonical_json(refs)
        await db.flush()
        for credential_id in previous - set(refs.values()):
            await self._revoke_credential(db, principal, row.id, credential_id)

    async def _validate_custom_credentials(
        self, db: AsyncSession, principal: Principal, row: CustomTool,
    ) -> None:
        refs = json.loads(row.header_credential_refs_json or '{}')
        for credential_id in refs.values():
            await self._validate_credential(db, principal, row.id, credential_id)

    async def update_custom_tool(
        self, db: AsyncSession, principal: Principal, tool_id: str, body: CustomToolInput,
    ) -> CustomTool:
        row = await self.load_custom_owned(db, principal, tool_id)
        self._validate_custom(body)
        row.name = body.name.strip()
        row.description = body.description
        row.http_method = body.http_method
        row.url_template = body.url_template.strip()
        row.parameters_json = canonical_json(body.parameters)
        row.timeout_seconds = body.timeout_seconds or row.timeout_seconds
        row.approval_required = bool(body.approval_required)
        row.enabled = bool(body.enabled)
        row.updater = principal.subject_id
        row.update_time = now_ms()
        await self._apply_header_credentials(
            db, principal, row, body, revoke_stale=True,
        )
        await self._validate_custom_credentials(db, principal, row)
        return row

    async def delete_custom_tool(
        self, db: AsyncSession, principal: Principal, tool_id: str,
    ) -> bool:
        row = await self.load_custom_owned(db, principal, tool_id)
        refs = json.loads(row.header_credential_refs_json or '{}')
        await db.delete(row)
        await db.flush()
        for credential_id in refs.values():
            await self._revoke_credential(db, principal, row.id, credential_id)
        return True

    # -- A2A peers --------------------------------------------------------------------

    async def peer_dto(
        self, db: AsyncSession, row: A2APeer,
        skills: list[A2ASkillDTO] | None = None,
    ) -> A2APeerDTO:
        return A2APeerDTO(
            id=row.id, name=row.name, card_url=row.card_url,
            card_hash=row.card_hash, protocol_version=row.protocol_version,
            interface_url=row.interface_url, credential_id=row.credential_id,
            allowed_skills=json.loads(row.allowed_skills_json or '[]'),
            skills=skills or [], timeout_seconds=row.timeout_seconds,
            enabled=bool(row.enabled), status=row.status,
            creator=row.creator, updater=row.updater,
            create_time=row.create_time, update_time=row.update_time,
        )

    async def _scoped_peer(
        self, db: AsyncSession, principal: Principal, peer_id: str,
    ) -> A2APeer | None:
        return await db.scalar(select(A2APeer).where(
            A2APeer.id == peer_id,
            A2APeer.organization_id == principal.organization_id,
        ))

    async def load_peer_visible(
        self, db: AsyncSession, principal: Principal, peer_id: str,
    ) -> A2APeer:
        row = await self._scoped_peer(db, principal, peer_id)
        if row is None:
            raise PlatformError('CONNECTOR_NOT_FOUND', 'A2A 对端不存在', 404)
        await authorize(db, principal, 'read', ResourceRef('a2a_peer', row.id))
        return row

    async def load_peer_owned(
        self, db: AsyncSession, principal: Principal, peer_id: str,
    ) -> A2APeer:
        row = await self._scoped_peer(db, principal, peer_id)
        if row is None:
            raise PlatformError('CONNECTOR_NOT_FOUND', 'A2A 对端不存在', 404)
        await authorize(db, principal, 'update', ResourceRef('a2a_peer', row.id))
        return row

    async def list_peers(self, db: AsyncSession, principal: Principal) -> list[A2APeerDTO]:
        rows = await self._list_scoped(db, principal, A2APeer, 'a2a_peer')
        return [await self.peer_dto(db, row) for row in rows]

    async def get_peer(
        self, db: AsyncSession, principal: Principal, peer_id: str,
    ) -> A2APeerDTO:
        return await self.peer_dto(db, await self.load_peer_visible(db, principal, peer_id))

    async def create_peer(
        self, db: AsyncSession, principal: Principal, body: A2APeerInput,
    ) -> A2APeer:
        owner_id = _user(principal)
        if body.credential and body.credential_id:
            _bad('credential 与 credentialId 不能同时提供')
        credential = body.credential or await self._resolve_credential(
            db, principal, body.credential_id,
        )
        card_url = validate_url(body.card_url, label='cardUrl')
        card = await self.a2a.fetch_card(
            card_url, credential=credential, timeout_seconds=body.timeout_seconds,
        )
        allowed = validate_allowed_skills(card, body.allowed_skills)
        now = now_ms()
        row = A2APeer(
            organization_id=principal.organization_id, owner_id=owner_id,
            department_id=await self._primary_department(db, owner_id),
            name=body.name.strip(), card_url=card_url,
            card_hash=card.card_hash, protocol_version=card.protocol_version,
            interface_url=validate_url(card.url, label='interfaceUrl'), credential_id=None,
            allowed_skills_json=canonical_json([item.id for item in allowed]),
            timeout_seconds=body.timeout_seconds or 30,
            enabled=bool(body.enabled), status='ACTIVE',
            creator=principal.subject_id, updater=principal.subject_id,
            create_time=now, update_time=now,
        )
        db.add(row)
        await db.flush()
        if body.credential:
            row.credential_id = await self._save_credential(
                db, principal, row.id, body.credential,
            )
        else:
            row.credential_id = body.credential_id
        await self._validate_credential(db, principal, row.id, row.credential_id)
        return row

    async def discover_peer(
        self, db: AsyncSession, principal: Principal, peer_id: str,
    ) -> A2APeerDTO:
        row = await self.load_peer_owned(db, principal, peer_id)
        credential = await self._resolve_credential(db, principal, row.credential_id)
        card = await self.a2a.fetch_card(
            row.card_url, credential=credential, timeout_seconds=row.timeout_seconds,
        )
        allowed = validate_allowed_skills(card, json.loads(row.allowed_skills_json or '[]'))
        row.card_hash = card.card_hash
        row.protocol_version = card.protocol_version
        row.interface_url = validate_url(card.url, label='interfaceUrl')
        row.allowed_skills_json = canonical_json([item.id for item in allowed])
        row.updater = principal.subject_id
        row.update_time = now_ms()
        await db.flush()
        return await self.peer_dto(db, row, skills=[
            A2ASkillDTO(id=item.id, name=item.name, description=item.description,
                        tags=list(item.tags))
            for item in card.skills
        ])

    async def delete_peer(
        self, db: AsyncSession, principal: Principal, peer_id: str,
    ) -> bool:
        row = await self.load_peer_owned(db, principal, peer_id)
        await db.delete(row)
        await db.flush()
        await self._revoke_credential(db, principal, row.id, row.credential_id)
        return True

    # -- tool refs and execution -------------------------------------------------------

    async def validate_tool_ref(
        self, db: AsyncSession, principal: Principal, reference: str,
    ) -> dict[str, Any]:
        """Resolve a ``toolRef`` into an immutable execution snapshot.

        Called both when saving a skill action and on every execution, so a revoked or
        deleted resource is rejected at call time rather than skipped.
        """
        kind, resource_id, extra = parse_tool_ref(reference)
        if kind == 'openapi':
            if not extra:
                raise PlatformError('CONNECTOR_TOOL_REF_INVALID', 'openapi toolRef 缺少 operation', 400)
            connector = await self._scoped_connector(db, principal, resource_id)
            if connector is None:
                raise PlatformError('CONNECTOR_NOT_FOUND', '连接器不存在', 404)
            operation = await db.scalar(select(OpenApiOperation).where(
                OpenApiOperation.id == extra,
                OpenApiOperation.connector_id == resource_id,
            ))
            if operation is None:
                raise PlatformError('CONNECTOR_OPERATION_NOT_FOUND', 'operation 不存在', 404)
            await authorize(db, principal, 'use', ResourceRef('openapi_connector', resource_id))
            if not connector.enabled or connector.status != 'ACTIVE':
                raise PlatformError('CONNECTOR_DISABLED', '连接器未启用', 403)
            if not operation.enabled:
                raise PlatformError('CONNECTOR_OPERATION_DISABLED', 'operation 未启用', 403)
            return {
                'kind': 'openapi', 'connector': connector, 'operation': operation,
                'tool_name': operation.tool_name,
                'side_effect_class': operation.side_effect_class,
                'approval_required': bool(operation.approval_required)
                or operation.side_effect_class == 'WRITE',
                'input_schema': json.loads(operation.input_schema_json or '{}'),
            }
        if kind == 'custom':
            if extra:
                raise PlatformError('CONNECTOR_TOOL_REF_INVALID', 'custom toolRef 不合法', 400)
            row = await self._scoped_custom(db, principal, resource_id)
            if row is None:
                raise PlatformError('CONNECTOR_NOT_FOUND', '自定义工具不存在', 404)
            await authorize(db, principal, 'use', ResourceRef('custom_tool', resource_id))
            if not row.enabled:
                raise PlatformError('CONNECTOR_DISABLED', '自定义工具未启用', 403)
            read = row.http_method in READ_HTTP_METHODS
            return {
                'kind': 'custom', 'tool': row, 'tool_name': custom_tool_name(row.name),
                'side_effect_class': 'READ' if read else 'WRITE',
                # A side-effecting custom tool always needs operation-level approval.
                'approval_required': bool(row.approval_required) or not read,
                'input_schema': json.loads(row.parameters_json or '{}'),
            }
        if kind == 'a2a':
            if not extra:
                raise PlatformError('CONNECTOR_TOOL_REF_INVALID', 'a2a toolRef 缺少 skill', 400)
            peer = await self._scoped_peer(db, principal, resource_id)
            if peer is None:
                raise PlatformError('CONNECTOR_NOT_FOUND', 'A2A 对端不存在', 404)
            await authorize(db, principal, 'use', ResourceRef('a2a_peer', resource_id))
            if not peer.enabled or peer.status != 'ACTIVE':
                raise PlatformError('CONNECTOR_DISABLED', 'A2A 对端未启用', 403)
            if extra not in json.loads(peer.allowed_skills_json or '[]'):
                raise PlatformError(
                    'A2A_SKILL_NOT_ALLOWED', f'未允许调用 A2A skill {extra}', 403,
                )
            return {
                'kind': 'a2a', 'peer': peer, 'skill_id': extra,
                'tool_name': a2a_skill_tool_name(resource_id, extra),
                'side_effect_class': 'WRITE', 'approval_required': True,
                'input_schema': {
                    'type': 'object',
                    'properties': {
                        'text': {'type': 'string', 'description': '发送给对端的文本'},
                    },
                    'required': ['text'],
                    'additionalProperties': False,
                },
            }
        raise PlatformError('CONNECTOR_TOOL_REF_INVALID', 'toolRef 不合法', 400)

    @staticmethod
    def _require_approval(
        snapshot: dict[str, Any], context: ToolExecutionContext, require_approval: bool,
    ) -> None:
        if (snapshot['approval_required'] or require_approval) and not context.approved:
            raise PlatformError(
                'CONNECTOR_APPROVAL_REQUIRED', '需要 operation 级审批后才能执行', 403,
            )

    async def execute_ref(
        self, principal: Principal, reference: str, arguments: dict[str, Any], *,
        approval: str = NOT_REQUIRED, require_approval: bool = False,
        timeout_seconds: float | None = None,
        run_id: str = '', request_id: str = '',
    ) -> str:
        async with self.database.sessions.begin() as db:
            return await self.execute_in_db(
                db, principal, reference, arguments, approval=approval,
                require_approval=require_approval, timeout_seconds=timeout_seconds,
                run_id=run_id, request_id=request_id,
            )

    async def execute_in_db(
        self, db: AsyncSession, principal: Principal, reference: str,
        arguments: dict[str, Any], *, approval: str = NOT_REQUIRED,
        require_approval: bool = False, timeout_seconds: float | None = None,
        run_id: str = '', request_id: str = '',
    ) -> str:
        snapshot = await self.validate_tool_ref(db, principal, reference)
        context = ToolExecutionContext(
            principal=principal, run_id=run_id, tool_id=reference,
            request_id=request_id,
            timeout_seconds=timeout_seconds or self.settings.connector_timeout_seconds,
            approval=approval,
        )
        self._require_approval(snapshot, context, require_approval)
        schema = snapshot.get('input_schema') or {}
        if schema:
            try:
                jsonschema.Draft202012Validator(schema).validate(arguments)
            except jsonschema.ValidationError as exc:
                # Only the validator message is surfaced; it never contains the instance.
                raise PlatformError(
                    'CONNECTOR_OPERATION_ARGS',
                    f'参数不符合 schema：{exc.message}', 400,
                ) from exc
            except jsonschema.SchemaError as exc:
                raise PlatformError(
                    'CONNECTOR_SPEC_INVALID', f'参数 schema 不合法：{exc.message}', 400,
                ) from exc
        if snapshot['kind'] == 'openapi':
            return await self._run_openapi(db, snapshot, arguments, context)
        if snapshot['kind'] == 'custom':
            return await self._run_custom(db, snapshot, arguments, context)
        return await self._run_a2a(db, snapshot, arguments, context)

    def action_definition(
        self, principal: Principal, *, name: str, description: str, tool_ref: str,
        input_schema: dict[str, Any], approval_required: bool,
    ) -> ToolDefinition:
        """Build a skill-action :class:`ToolDefinition` for runtime registration.

        The executor never self-approves: an action marked ``approvalRequired`` (or a
        WRITE/approval-gated toolRef) fails unless an approval is supplied by the caller.
        """
        if not TOOL_NAME_RE.match(name):
            raise PlatformError('SKILL_ACTION_NAME_INVALID', 'action 名称不合法', 400)

        async def executor(arguments: dict[str, Any]) -> str:
            return await self.execute_ref(
                principal, tool_ref, arguments,
                require_approval=bool(approval_required),
            )

        return ToolDefinition(
            spec=ToolSpec(name=name, description=description, parameters=input_schema),
            executor=executor, tool_id=tool_ref,
        )

    async def _run_openapi(self, db, snapshot, arguments, context) -> str:
        connector: OpenApiConnector = snapshot['connector']
        operation: OpenApiOperation = snapshot['operation']
        layout = request_layout(connector.spec_json, operation.operation_key)
        allowed = layout.path_params | layout.query_params | layout.body_properties
        if layout.raw_body_key:
            allowed |= {layout.raw_body_key}
        unknown = set(arguments) - allowed
        if unknown:
            raise PlatformError(
                'CONNECTOR_OPERATION_ARGS',
                f'参数不在 operation 快照中：{", ".join(sorted(unknown))}', 400,
            )
        path = operation.path
        for name in layout.path_params:
            if name not in arguments:
                raise PlatformError('CONNECTOR_OPERATION_ARGS', f'缺少路径参数 {name}', 400)
            path = path.replace(f'{{{name}}}', quote(str(arguments[name]), safe=''))
        params = {
            name: _query_value(arguments[name])
            for name in layout.query_params if name in arguments
        }
        json_body: Any = None
        if layout.raw_body_key:
            json_body = arguments.get(layout.raw_body_key)
        elif layout.body_properties:
            json_body = {
                name: arguments[name] for name in layout.body_properties
                if name in arguments
            }
        headers = {'Content-Type': 'application/json'} if json_body is not None else {}
        credential = await self._resolve_credential(db, context.principal, connector.credential_id)
        if credential:
            headers['Authorization'] = f'Bearer {credential}'
        response = await self.outbound.request(
            operation.http_method, f'{connector.base_url}{path}', headers=headers,
            params=params or None, json_body=json_body,
            timeout_seconds=context.timeout_seconds,
        )
        return response.text or '(空响应)'

    async def _run_custom(self, db, snapshot, arguments, context) -> str:
        row: CustomTool = snapshot['tool']
        refs = json.loads(row.header_credential_refs_json or '{}')
        headers = {'Content-Type': 'application/json'}
        for header, credential_id in refs.items():
            credential = await self._resolve_credential(db, context.principal, credential_id)
            if credential:
                headers[header.strip()] = credential
        template = row.url_template
        consumed: set[str] = set()
        for name, value in arguments.items():
            token = f'{{{name}}}'
            if token in template:
                template = template.replace(token, quote(str(value), safe=''))
                consumed.add(name)
        path_part, separator, rest = template.partition('?')
        url = path_part + (f'?{rest}' if separator else '')
        remaining = {name: value for name, value in arguments.items() if name not in consumed}
        if row.http_method in READ_HTTP_METHODS:
            response = await self.outbound.request(
                row.http_method, url, headers=headers,
                params={name: _query_value(value) for name, value in remaining.items()} or None,
                timeout_seconds=context.timeout_seconds,
            )
        else:
            response = await self.outbound.request(
                row.http_method, url, headers=headers, json_body=remaining,
                timeout_seconds=context.timeout_seconds,
            )
        return response.text or '(空响应)'

    async def _run_a2a(self, db, snapshot, arguments, context) -> str:
        peer: A2APeer = snapshot['peer']
        text = arguments.get('text')
        if not isinstance(text, str):
            raise PlatformError('A2A_INVALID_ARGUMENTS', '缺少文本参数', 400)
        credential = await self._resolve_credential(db, context.principal, peer.credential_id)
        result = await self.a2a.send(
            peer.interface_url, text=text, skill_id=snapshot['skill_id'],
            credential=credential, timeout_seconds=context.timeout_seconds,
        )
        return result.text
