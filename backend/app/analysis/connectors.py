"""Read-only SaaS/ERP business connectors for the analysis domain (WS9).

A connector is modelled as an *analysis source*: an allowlisted set of named, side-effect
free GET operations plus an explicit field mapping. The model never chooses a URL, an HTTP
method or a header: it asks for ``operationKey`` and the service builds the one request the
operator configured. Only GET is representable, only declared query parameters are
forwarded, and the request goes through the same SSRF-guarded outbound transport used by
custom tools. Credential values live in the encrypted ``credentials`` table (purpose
``connector:<id>``) and are never returned.

A response that is larger than the page budget, does not match the declared schema, or
runs past ``maxPages`` fails closed with an explicit error instead of returning partial
data as if it were complete.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.entities import BusinessConnector
from app.api.errors import PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import Credential
from app.auth.principal import Principal
from app.governance.audit import SecurityEventService
from app.settings import Settings
from app.tools.outbound import OutboundClient

_MAPPING_TYPES = frozenset({'STRING', 'INTEGER', 'NUMBER', 'BOOLEAN'})
_MAX_OPERATIONS = 50
_MAX_FIELDS = 200


def _json_object(raw: str | None, fallback: Any) -> Any:
    try:
        value = json.loads(raw or '')
    except (TypeError, ValueError):
        return fallback
    return value if isinstance(value, (dict, list)) else fallback


def _dig(items: Any, path: str) -> Any:
    found, value = _lookup(items, path)
    return value if found else None


def _lookup(items: Any, path: str) -> tuple[bool, Any]:
    if not path:
        return True, items
    current = items
    for segment in path.split('.'):
        if isinstance(current, dict) and segment in current:
            current = current[segment]
        elif isinstance(current, list) and segment.isdigit() and int(segment) < len(current):
            current = current[int(segment)]
        else:
            return False, None
    return True, current


def _scalar(value: Any, type_name: str) -> Any:
    if value is None:
        return None
    if type_name == 'STRING':
        if isinstance(value, (str, int, float, bool)):
            return str(value)
        raise ValueError('STRING')
    if type_name == 'INTEGER':
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError('INTEGER')
        return value
    if type_name == 'NUMBER':
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError('NUMBER')
        return value
    if type_name == 'BOOLEAN':
        if not isinstance(value, bool):
            raise ValueError('BOOLEAN')
        return value
    raise ValueError(type_name)


class BusinessConnectorService:
    def __init__(
        self, settings: Settings, *,
        outbound: OutboundClient | None = None,
        credentials: CredentialService | None = None,
    ):
        self.settings = settings
        self.outbound = outbound or OutboundClient(settings)
        self.credentials = credentials or CredentialService(settings)
        self.security = SecurityEventService(settings)

    # ---- DTO ---------------------------------------------------------------
    def dto(self, row: BusinessConnector) -> dict[str, Any]:
        return {
            'id': row.id,
            'name': row.name,
            'baseUrl': row.base_url,
            'allowedReadOperations': _json_object(
                row.allowed_read_operations_json, [],
            ),
            'semanticMapping': _json_object(row.semantic_mapping_json, {}),
            'pageConfig': _json_object(row.page_config_json, {}),
            'status': row.status,
            'hasCredential': bool(row.credential_id),
            'creator': row.creator,
            'updater': row.updater,
            'createTime': row.create_time,
            'updateTime': row.update_time,
        }

    # ---- CRUD --------------------------------------------------------------
    async def list(
        self, db: AsyncSession, principal: Principal, datasource_id: str,
    ) -> list[BusinessConnector]:
        await self._require_datasource(db, principal, datasource_id)
        rows = await db.scalars(select(BusinessConnector).where(
            BusinessConnector.organization_id == principal.organization_id,
        ).order_by(BusinessConnector.update_time.desc(), BusinessConnector.id))
        return list(rows)

    async def load(
        self, db: AsyncSession, principal: Principal, connector_id: str,
    ) -> BusinessConnector:
        row = await db.scalar(select(BusinessConnector).where(
            BusinessConnector.id == connector_id,
            BusinessConnector.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '业务连接器不存在', 404)
        return row

    async def _require_datasource(self, db, principal, datasource_id):
        from app.analysis.datasources import DatasourceService

        return await DatasourceService(self.settings).load(db, principal, datasource_id)

    async def create(
        self, db: AsyncSession, principal: Principal, datasource_id: str, body,
    ) -> BusinessConnector:
        await self._require_datasource(db, principal, datasource_id)
        values = self._validated(body)
        owner_id = principal.user_id if principal.kind == 'USER' else None
        row = BusinessConnector(
            organization_id=principal.organization_id,
            department_id=None,
            owner_id=owner_id,
            creator=principal.subject_id,
            updater=principal.subject_id,
            **values,
        )
        db.add(row)
        await db.flush()
        await self._save_secret(db, principal, row, getattr(body, 'secret', None))
        await db.flush()
        return row

    async def update(
        self, db: AsyncSession, principal: Principal, datasource_id: str,
        connector_id: str, body,
    ) -> BusinessConnector:
        await self._require_datasource(db, principal, datasource_id)
        row = await self.load(db, principal, connector_id)
        for key, value in self._validated(body).items():
            setattr(row, key, value)
        row.updater = principal.subject_id
        await db.flush()
        await self._save_secret(db, principal, row, getattr(body, 'secret', None))
        await db.flush()
        return row

    def _validated(self, body) -> dict[str, Any]:
        name = (getattr(body, 'name', '') or '').strip()
        if not name:
            raise PlatformError('COMMON_400', '连接器名称不能为空', 400)
        base_url = (getattr(body, 'base_url', '') or '').strip()
        if not base_url.startswith(('http://', 'https://')):
            raise PlatformError('CONNECTOR_URL_INVALID', 'baseUrl 只允许 http(s)', 400)
        operations = getattr(body, 'allowed_read_operations', None) or []
        if not isinstance(operations, list) or not operations:
            raise PlatformError('CONNECTOR_OPERATION_INVALID', '至少配置一个只读操作', 400)
        if len(operations) > _MAX_OPERATIONS:
            raise PlatformError('CONNECTOR_OPERATION_INVALID', '只读操作数量超限', 400)
        seen: set[str] = set()
        normalized: list[dict[str, Any]] = []
        for operation in operations:
            if not isinstance(operation, dict):
                raise PlatformError('CONNECTOR_OPERATION_INVALID', '操作必须是对象', 400)
            key = str(operation.get('key') or '').strip()
            path = str(operation.get('path') or '').strip()
            if not key or key in seen:
                raise PlatformError('CONNECTOR_OPERATION_INVALID', '操作 key 缺失或重复', 400)
            if not path.startswith('/') or '://' in path or path.startswith('//'):
                raise PlatformError('CONNECTOR_OPERATION_INVALID', '操作 path 必须是相对路径', 400)
            if str(operation.get('method') or 'GET').upper() != 'GET':
                raise PlatformError('CONNECTOR_OPERATION_INVALID', '业务连接器只允许 GET', 400)
            query = operation.get('queryParams') or []
            if not isinstance(query, list) or not all(isinstance(q, str) for q in query):
                raise PlatformError('CONNECTOR_OPERATION_INVALID', 'queryParams 必须是字符串数组', 400)
            seen.add(key)
            normalized.append({'key': key, 'path': path, 'queryParams': list(query)})

        mapping = getattr(body, 'semantic_mapping', None) or {}
        if not isinstance(mapping, dict):
            raise PlatformError('CONNECTOR_MAPPING_INVALID', 'semanticMapping 必须是对象', 400)
        fields = mapping.get('fields') or []
        if not isinstance(fields, list) or not fields or len(fields) > _MAX_FIELDS:
            raise PlatformError('CONNECTOR_MAPPING_INVALID', 'semanticMapping.fields 无效', 400)
        for field in fields:
            if not isinstance(field, dict):
                raise PlatformError('CONNECTOR_MAPPING_INVALID', '字段映射必须是对象', 400)
            if not str(field.get('name') or '').strip():
                raise PlatformError('CONNECTOR_MAPPING_INVALID', '字段映射缺少 name', 400)
            if str(field.get('type') or 'STRING').upper() not in _MAPPING_TYPES:
                raise PlatformError('CONNECTOR_MAPPING_INVALID', '字段类型不受支持', 400)

        page = getattr(body, 'page_config', None) or {}
        if not isinstance(page, dict):
            raise PlatformError('CONNECTOR_MAPPING_INVALID', 'pageConfig 必须是对象', 400)
        page_size = page.get('pageSize', 50)
        if not isinstance(page_size, int) or isinstance(page_size, bool) or not 1 <= page_size <= 500:
            raise PlatformError('CONNECTOR_MAPPING_INVALID', 'pageConfig.pageSize 不合法', 400)
        max_pages = page.get('maxPages', 20)
        if not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= 100:
            raise PlatformError('CONNECTOR_MAPPING_INVALID', 'pageConfig.maxPages 不合法', 400)

        status = str(getattr(body, 'status', 'ACTIVE') or 'ACTIVE').upper()
        if status not in {'ACTIVE', 'DISABLED'}:
            raise PlatformError('COMMON_400', 'status 只能是 ACTIVE 或 DISABLED', 400)

        return {
            'name': name,
            'base_url': base_url,
            'allowed_read_operations_json': json.dumps(normalized, ensure_ascii=False),
            'semantic_mapping_json': json.dumps(mapping, ensure_ascii=False, sort_keys=True),
            'page_config_json': json.dumps(page, ensure_ascii=False, sort_keys=True),
            'status': status,
        }

    async def _save_secret(self, db, principal, row, secret) -> None:
        if not secret:
            return
        try:
            credential = await self.credentials.save(
                db, principal, purpose=f'connector:{row.id}',
                credential_id=row.credential_id, value=secret,
            )
        except ValueError as exc:
            raise PlatformError(
                'CONNECTOR_CREDENTIAL_UNAVAILABLE', '连接器凭据加密不可用', 500,
            ) from exc
        row.credential_id = credential.id if credential else None

    async def _secret(self, db: AsyncSession, row: BusinessConnector) -> str:
        if not row.credential_id:
            return ''
        credential = await db.get(Credential, row.credential_id)
        if credential is None or credential.organization_id != row.organization_id:
            return ''
        try:
            return self.credentials.decrypt(EncryptedSecret(
                credential.ciphertext, credential.key_version,
            ))
        except ValueError as exc:
            raise PlatformError(
                'CONNECTOR_CREDENTIAL_INVALID', '连接器凭据无法解密', 500,
            ) from exc

    # ---- read invocation ---------------------------------------------------
    async def invoke(
        self, db: AsyncSession, principal: Principal, connector_id: str,
        operation_key: str, params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = await self.load(db, principal, connector_id)
        if row.status != 'ACTIVE':
            raise PlatformError('CONNECTOR_DISABLED', '业务连接器未启用', 400)
        operations = _json_object(row.allowed_read_operations_json, [])
        operation = next(
            (item for item in operations if item.get('key') == operation_key), None,
        )
        if operation is None:
            raise PlatformError('CONNECTOR_OPERATION_NOT_ALLOWED', '未白名单的只读操作', 403)
        supplied = dict(params or {})
        unknown = set(supplied) - set(operation.get('queryParams') or [])
        if unknown:
            raise PlatformError('CONNECTOR_PARAM_NOT_ALLOWED', '未配置的查询参数', 400)

        mapping = _json_object(row.semantic_mapping_json, {})
        fields = mapping.get('fields') or []
        page = _json_object(row.page_config_json, {})
        page_size = int(page.get('pageSize', 50))
        max_pages = int(page.get('maxPages', 20))
        page_param = page.get('pageParam') or 'page'
        size_param = page.get('pageSizeParam') or 'pageSize'
        items_path = page.get('itemsPath') or ''
        total_path = page.get('totalPath') or ''

        secret = await self._secret(db, row)
        headers = {'Authorization': f'Bearer {secret}'} if secret else {}
        url = row.base_url.rstrip('/') + operation['path']

        records: list[dict[str, Any]] = []
        total: int | None = None
        pages = 0
        exhausted = False
        while pages < max_pages:
            query = {**supplied, page_param: pages + 1, size_param: page_size}
            response = await self.outbound.request(
                'GET', url, headers=headers, params=query,
                max_bytes=self.settings.connector_max_response_bytes,
            )
            payload = response.json if response.json is not None else _json_object(
                response.text, None,
            )
            items = _dig(payload, items_path)
            if not isinstance(items, list):
                raise PlatformError('CONNECTOR_SCHEMA_MISMATCH', '响应缺少记录数组', 502)
            if total is None and total_path:
                raw_total = _dig(payload, total_path)
                total = raw_total if isinstance(raw_total, int) else None
            for item in items:
                if not isinstance(item, dict):
                    raise PlatformError('CONNECTOR_SCHEMA_MISMATCH', '记录不是对象', 502)
                records.append(self._project(item, fields))
            pages += 1
            if len(items) < page_size:
                exhausted = True
                break
            if total is not None and len(records) >= total:
                exhausted = True
                break
        if not exhausted:
            raise PlatformError(
                'CONNECTOR_RESULT_TRUNCATED', '连接器结果超出分页上限，拒绝返回不完整数据', 502,
            )

        await self.security.append(
            db,
            organization_id=row.organization_id,
            action='analysis.business_connector.invoke',
            decision='ALLOW',
            actor=principal.subject_id,
            resource_kind='business_connector',
            resource_id=row.id,
            metadata={'operation': operation_key, 'records': len(records), 'pages': pages},
        )
        return {
            'connectorId': row.id,
            'operation': operation_key,
            'fields': [{'name': str(f.get('name')), 'type': str(
                f.get('type') or 'STRING').upper()} for f in fields],
            'records': records,
            'rowCount': len(records),
            'pages': pages,
            'complete': True,
        }

    @staticmethod
    def _project(item: dict[str, Any], fields: list[dict[str, Any]]) -> dict[str, Any]:
        record: dict[str, Any] = {}
        for field in fields:
            name = str(field.get('name') or '').strip()
            type_name = str(field.get('type') or 'STRING').upper()
            found, raw = _lookup(item, str(field.get('path') or '').strip())
            if not found:
                raise PlatformError(
                    'CONNECTOR_SCHEMA_MISMATCH', f'记录缺少映射字段 {name}', 502,
                )
            try:
                record[name] = _scalar(raw, type_name)
            except ValueError as exc:
                raise PlatformError(
                    'CONNECTOR_SCHEMA_MISMATCH',
                    f'字段 {name} 与声明类型 {type_name} 不匹配', 502,
                ) from exc
        return record