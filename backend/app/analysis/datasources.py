"""Datasource CRUD, connection testing, introspection and the semantic catalog.

Passwords live only in the encrypted ``credentials`` table (purpose ``datasource:<id>``) and
are never returned by the API. PostgreSQL, MySQL, Oracle, SQL Server and SQLite are accepted;
an unsupported type (for example MongoDB) fails closed with
``ANALYSIS_DRIVER_UNSUPPORTED`` rather than being silently downgraded.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.drivers import ConnectionSpec
from app.analysis.entities import Datasource
from app.analysis.executor import SqlExecutor
from app.analysis.schemas import (
    DATASOURCE_TYPES,
    CatalogItem,
    CatalogTable,
    ConnectionInput,
    DatasourceDTO,
    DatasourceInput,
)
from app.analysis.structure import (
    ConfiguredTable,
    parse_structure,
    validate_structure_json,
)
from app.api.errors import PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import Credential, UserDepartment
from app.auth.principal import Principal
from app.settings import Settings

# Fields a client may set directly on the row; credentials are handled separately.
_ROW_FIELDS = (
    'name', 'db_type', 'host', 'port', 'database_name', 'url', 'username',
    'schema_name', 'remark', 'enabled',
)


def _normalize_db_type(value: str | None) -> str:
    db_type = (value or '').strip().upper()
    if db_type not in DATASOURCE_TYPES:
        raise PlatformError(
            'ANALYSIS_DRIVER_UNSUPPORTED', f'暂不支持的数据源类型：{value or ""}', 400,
        )
    return db_type


class DatasourceService:
    def __init__(self, settings: Settings, executor: SqlExecutor | None = None):
        self.settings = settings
        self.credentials = CredentialService(settings)
        self.executor = executor or SqlExecutor(settings)

    def dto(self, row: Datasource) -> DatasourceDTO:
        return DatasourceDTO(
            id=row.id,
            name=row.name,
            db_type=row.db_type,
            host=row.host or '',
            port=row.port,
            database_name=row.database_name or '',
            url=row.url or '',
            username=row.username or '',
            password='',
            schema_name=row.schema_name or '',
            structure_json=row.structure_json or '',
            remark=row.remark or '',
            enabled=bool(row.enabled),
            creator=row.creator,
            updater=row.updater,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def list(self, db: AsyncSession, principal: Principal) -> list[Datasource]:
        rows = await db.scalars(select(Datasource).where(
            Datasource.organization_id == principal.organization_id,
        ).order_by(Datasource.update_time.desc(), Datasource.id))
        return list(rows)

    async def load(
        self, db: AsyncSession, principal: Principal, datasource_id: str,
    ) -> Datasource:
        row = await db.scalar(select(Datasource).where(
            Datasource.id == datasource_id,
            Datasource.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '数据源不存在', 404)
        return row

    def _validated(self, body: DatasourceInput, current: Datasource | None) -> dict:
        values = body.model_dump(exclude_unset=True, by_alias=False)
        values.pop('password', None)
        values.pop('structure_json', None)
        if 'name' in values and values['name'] is not None:
            values['name'] = str(values['name']).strip()
        name = values.get('name', current.name if current else None)
        if not name or not str(name).strip():
            raise PlatformError('COMMON_400', '数据源名称不能为空', 400)
        db_type = values.get('db_type', current.db_type if current else None)
        values['db_type'] = _normalize_db_type(db_type)
        if body.structure_json is not None:
            values['structure_json'] = validate_structure_json(body.structure_json)
        return values

    async def _save_password(
        self, db: AsyncSession, principal: Principal, row: Datasource, password: str | None,
    ) -> None:
        if not password:
            return
        try:
            credential = await self.credentials.save(
                db, principal, purpose=f'datasource:{row.id}',
                credential_id=row.credential_id, value=password,
            )
        except ValueError as exc:
            raise PlatformError(
                'ANALYSIS_CREDENTIAL_UNAVAILABLE', '数据源凭据加密不可用', 500,
            ) from exc
        row.credential_id = credential.id if credential else None

    async def create(
        self, db: AsyncSession, principal: Principal, body: DatasourceInput,
    ) -> Datasource:
        values = self._validated(body, None)
        owner_id = principal.user_id if principal.kind == 'USER' else None
        department_id = None
        if owner_id:
            department_id = await db.scalar(select(UserDepartment.department_id).where(
                UserDepartment.user_id == owner_id,
                UserDepartment.is_primary.is_(True),
            ))
        row = Datasource(
            organization_id=principal.organization_id,
            owner_id=owner_id,
            department_id=department_id,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        for key, value in values.items():
            setattr(row, key, value)
        db.add(row)
        await db.flush()
        await self._save_password(db, principal, row, body.password)
        await db.flush()
        return row

    async def update(
        self, db: AsyncSession, principal: Principal, datasource_id: str,
        body: DatasourceInput,
    ) -> Datasource:
        row = await self.load(db, principal, datasource_id)
        for key, value in self._validated(body, row).items():
            setattr(row, key, value)
        row.updater = principal.subject_id
        await db.flush()
        await self._save_password(db, principal, row, body.password)
        await db.flush()
        return row

    async def delete(
        self, db: AsyncSession, principal: Principal, datasource_id: str,
    ) -> bool:
        row = await self.load(db, principal, datasource_id)
        credential = (
            await db.get(Credential, row.credential_id) if row.credential_id else None
        )
        row.credential_id = None
        if credential is not None:
            await db.delete(credential)
        await db.delete(row)
        await db.flush()
        return True

    async def _password(self, db: AsyncSession, row: Datasource) -> str:
        if not row.credential_id:
            return ''
        credential = await db.get(Credential, row.credential_id)
        if credential is None or credential.organization_id != row.organization_id:
            return ''
        try:
            return self.credentials.decrypt(
                EncryptedSecret(credential.ciphertext, credential.key_version),
            )
        except ValueError as exc:
            raise PlatformError(
                'ANALYSIS_CREDENTIAL_INVALID', '数据源凭据无法解密', 500,
            ) from exc

    async def connection_spec(
        self, db: AsyncSession, row: Datasource,
    ) -> ConnectionSpec:
        return ConnectionSpec(
            db_type=row.db_type,
            host=row.host or '',
            port=row.port,
            database=row.database_name or '',
            username=row.username or '',
            password=await self._password(db, row),
            schema=row.schema_name or '',
            url=row.url or '',
        )

    async def test_connection(self, body: ConnectionInput) -> bool:
        spec = ConnectionSpec(
            db_type=_normalize_db_type(body.db_type),
            host=body.host or '',
            port=body.port,
            database=body.database_name or '',
            username=body.username or '',
            password=body.password or '',
            schema=body.schema_name or '',
            url=body.url or '',
        )
        return await self.executor.test_connection(spec)

    async def introspect(
        self, db: AsyncSession, principal: Principal, datasource_id: str,
    ) -> list[dict]:
        row = await self.load(db, principal, datasource_id)
        return await self.executor.introspect(await self.connection_spec(db, row))

    async def structure(
        self, db: AsyncSession, principal: Principal, datasource_id: str,
    ) -> str:
        return (await self.load(db, principal, datasource_id)).structure_json or ''

    async def save_structure(
        self, db: AsyncSession, principal: Principal, datasource_id: str, raw: str,
    ) -> str:
        row = await self.load(db, principal, datasource_id)
        row.structure_json = validate_structure_json(raw)
        row.updater = principal.subject_id
        await db.flush()
        return row.structure_json

    async def catalog(
        self, db: AsyncSession, principal: Principal,
    ) -> list[CatalogItem]:
        rows = await db.scalars(select(Datasource).where(
            Datasource.organization_id == principal.organization_id,
            Datasource.enabled.is_(True),
        ).order_by(Datasource.update_time.desc(), Datasource.id))
        catalog: list[CatalogItem] = []
        for row in rows:
            tables = parse_structure(row.structure_json)
            if not tables:
                # Datasources without any imported+enabled table are not offered to users.
                continue
            catalog.append(CatalogItem(
                datasource_id=row.id,
                datasource_name=row.name,
                db_type=row.db_type,
                tables=[self._catalog_table(table) for table in tables],
            ))
        return catalog

    def _catalog_table(self, table: ConfiguredTable) -> CatalogTable:
        return CatalogTable(
            name=table.name,
            source_name=table.source_name,
            comment=table.comment,
            column_count=len(table.columns),
        )
