"""Model catalog service.

Price fields are stored as decimal amounts in CNY: TOKEN billing is per 1,000 tokens,
TIMES billing is per call. ``contextWindow`` is the maximum input window in tokens and is
consumed by the T5 context budget. Values are configuration, not billing records; T12
snapshots the effective price on each model call.
"""

import json
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import Credential
from app.auth.principal import Principal
from app.billing.adapters import instrument_adapter
from app.models.adapters import ModelAdapter, create_adapter
from app.models.entities import Model
from app.models.schemas import ModelDTO, ModelInput
from app.models.types import ModelConfig
from app.settings import Settings

MODEL_TYPES = frozenset({'CHAT', 'REASONING', 'EMBEDDINGS'})
_TYPE_ALIASES = {'EMBEDDING': 'EMBEDDINGS'}


def normalize_type(value: str) -> str:
    normalized = value.strip().upper()
    return _TYPE_ALIASES.get(normalized, normalized)


def parse_config(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class ModelService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.credentials = CredentialService(settings)

    def dto(self, row: Model) -> ModelDTO:
        return ModelDTO(
            id=row.id,
            name=row.name,
            type=row.type,
            provider=row.provider,
            model=row.model,
            max_token=row.max_token,
            temperature=row.temperature,
            top_p=row.top_p,
            timeout=row.timeout,
            base_url=row.base_url,
            endpoint=row.endpoint,
            config_json=parse_config(row.config_json),
            api_key='',
            secret_key='',
            billing_type=row.billing_type or 'TOKEN',
            input_price=float(row.input_price or 0),
            output_price=float(row.output_price or 0),
            times_price=float(row.times_price or 0),
            context_window=row.context_window,
            creator=row.creator,
            updater=row.updater,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def list(self, db: AsyncSession, principal: Principal) -> list[Model]:
        rows = await db.scalars(select(Model).where(
            Model.organization_id == principal.organization_id,
        ).order_by(Model.create_time.desc(), Model.id))
        return list(rows)

    async def load(self, db: AsyncSession, principal: Principal, model_id: str) -> Model:
        row = await db.scalar(select(Model).where(
            Model.id == model_id,
            Model.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '模型不存在', 404)
        return row

    def _validated(self, body: ModelInput, current: Model | None) -> dict:
        values = body.model_dump(exclude_unset=True, by_alias=False)
        # Credentials are stored encrypted; they are never columns on the model row.
        values.pop('api_key', None)
        values.pop('secret_key', None)
        for field in ('name', 'type', 'provider', 'model'):
            value = values.get(field, getattr(current, field, None) if current else None)
            if not value or not str(value).strip():
                raise PlatformError('COMMON_400', f'{field} 不能为空', 400)
        model_type = normalize_type(
            str(values.get('type', current.type if current else ''))
        )
        if model_type not in MODEL_TYPES:
            raise PlatformError(
                'MODEL_TYPE_UNSUPPORTED', f'一期不支持模型类型 {model_type}', 400,
            )
        values['type'] = model_type
        if 'provider' in values and values['provider']:
            values['provider'] = str(values['provider']).strip().upper()

        config = values.get('config_json')
        if config is None:
            config = parse_config(current.config_json) if current else {}
        if not isinstance(config, dict):
            raise PlatformError('COMMON_400', 'configJson 必须是对象', 400)
        values['config_json'] = json.dumps(config, ensure_ascii=False, sort_keys=True)

        if model_type == 'EMBEDDINGS':
            dimension = config.get('dimension')
            if not isinstance(dimension, int) or isinstance(dimension, bool) or dimension <= 0:
                raise PlatformError(
                    'MODEL_DIMENSION_REQUIRED',
                    '向量模型必须在 configJson.dimension 中声明正整数维度',
                    400,
                )
        for price in ('input_price', 'output_price', 'times_price'):
            if price in values and values[price] is not None:
                values[price] = Decimal(str(values[price]))
        if values.get('billing_type'):
            billing_type = str(values['billing_type']).strip().upper()
            if billing_type not in {'TOKEN', 'TIMES'}:
                raise PlatformError(
                    'MODEL_BILLING_UNSUPPORTED', f'未知计费方式 {billing_type}', 400,
                )
            values['billing_type'] = billing_type
        return values

    async def _apply_secret(
        self, db: AsyncSession, principal: Principal, row: Model, body: ModelInput,
    ) -> None:
        provided = {}
        if body.api_key:
            provided['apiKey'] = body.api_key
        if body.secret_key:
            provided['secretKey'] = body.secret_key
        if not provided:
            return
        current = await self.secrets(db, row)
        merged = {**current, **provided}
        try:
            credential = await self.credentials.save(
                db, principal, purpose=f'model:{row.id}',
                credential_id=row.credential_id,
                value=json.dumps(merged, ensure_ascii=False),
            )
        except ValueError as exc:
            raise PlatformError(
                'MODEL_CREDENTIAL_UNAVAILABLE', '模型凭据加密不可用', 500,
            ) from exc
        row.credential_id = credential.id if credential else None

    async def secrets(self, db: AsyncSession, row: Model) -> dict[str, str]:
        if not row.credential_id:
            return {}
        credential = await db.get(Credential, row.credential_id)
        if credential is None or credential.organization_id != row.organization_id:
            return {}
        try:
            raw = self.credentials.decrypt(
                EncryptedSecret(credential.ciphertext, credential.key_version)
            )
        except ValueError as exc:
            raise PlatformError('MODEL_CREDENTIAL_INVALID', '模型凭据无法解密', 500) from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {'apiKey': raw}
        return {key: value for key, value in data.items()
                if isinstance(value, str) and value}

    async def create(
        self, db: AsyncSession, principal: Principal, body: ModelInput,
    ) -> Model:
        values = self._validated(body, None)
        row = Model(organization_id=principal.organization_id,
                    creator=principal.subject_id, updater=principal.subject_id)
        for key, value in values.items():
            setattr(row, key, value)
        db.add(row)
        await db.flush()
        await self._apply_secret(db, principal, row, body)
        await db.flush()
        return row

    async def update(
        self, db: AsyncSession, principal: Principal, model_id: str, body: ModelInput,
    ) -> Model:
        row = await self.load(db, principal, model_id)
        values = self._validated(body, row)
        for key, value in values.items():
            setattr(row, key, value)
        row.updater = principal.subject_id
        await db.flush()
        await self._apply_secret(db, principal, row, body)
        await db.flush()
        return row

    async def delete(
        self, db: AsyncSession, principal: Principal, model_id: str,
    ) -> bool:
        row = await self.load(db, principal, model_id)
        credential = await db.get(Credential, row.credential_id) if row.credential_id else None
        row.credential_id = None
        if credential is not None:
            await db.delete(credential)
        await db.delete(row)
        await db.flush()
        return True

    async def adapter(
        self, db: AsyncSession, row: Model, client: httpx.AsyncClient,
    ) -> ModelAdapter:
        secrets = await self.secrets(db, row)
        adapter = create_adapter(ModelConfig(
            provider=row.provider,
            type=row.type,
            model=row.model,
            base_url=row.base_url,
            endpoint=row.endpoint,
            api_key=secrets.get('apiKey'),
            secret_key=secrets.get('secretKey'),
            timeout_seconds=row.timeout * 60 if row.timeout else None,
            temperature=row.temperature,
            top_p=row.top_p,
            max_tokens=row.max_token,
            config_json=parse_config(row.config_json),
        ), client)
        # The single metering egress: every adapter handed out is instrumented so no
        # caller can bypass usage accounting. Prices are snapshotted from the row.
        return instrument_adapter(
            adapter,
            billing_type=row.billing_type,
            input_price=row.input_price,
            output_price=row.output_price,
            times_price=row.times_price,
            model_id=row.id,
            model_name=row.name,
        )
