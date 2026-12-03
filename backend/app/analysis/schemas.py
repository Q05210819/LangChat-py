from pydantic import Field

from app.api.errors import PlatformDTO

# The frontend only offers these four engines. SQLite exists in the executor solely for
# automated tests and is deliberately not accepted from API callers.
DATASOURCE_TYPES = ('MYSQL', 'POSTGRESQL', 'ORACLE', 'SQLSERVER')


class DatasourceDTO(PlatformDTO):
    id: str
    name: str
    db_type: str
    host: str = ''
    port: int | None = None
    database_name: str = ''
    url: str = ''
    username: str = ''
    password: str = ''
    schema_name: str = ''
    structure_json: str = ''
    remark: str = ''
    enabled: bool = True
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class DatasourceInput(PlatformDTO):
    """Partial payload; ``name``/``dbType`` are required when creating."""

    name: str | None = Field(default=None, max_length=200)
    db_type: str | None = Field(default=None, max_length=20)
    host: str | None = Field(default=None, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    database_name: str | None = Field(default=None, max_length=200)
    url: str | None = Field(default=None, max_length=1000)
    username: str | None = Field(default=None, max_length=200)
    password: str | None = Field(default=None, max_length=4096)
    schema_name: str | None = Field(default=None, max_length=200)
    structure_json: str | None = None
    remark: str | None = Field(default=None, max_length=1000)
    enabled: bool | None = None


class ConnectionInput(PlatformDTO):
    db_type: str | None = Field(default=None, max_length=20)
    host: str | None = Field(default=None, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    database_name: str | None = Field(default=None, max_length=200)
    url: str | None = Field(default=None, max_length=1000)
    username: str | None = Field(default=None, max_length=200)
    password: str | None = Field(default=None, max_length=4096)
    schema_name: str | None = Field(default=None, max_length=200)


class StructureInput(PlatformDTO):
    structure_json: str = ''


class AnalysisRequest(PlatformDTO):
    conversation_id: str | None = None
    datasource_id: str = ''
    model_id: str | None = None
    question: str = ''
    table_names: list[str] = Field(default_factory=list)
    # WS9: attach an authorised semantic revision and/or force the query through review.
    semantic_model_id: str | None = None
    review_required: bool = False


class SemanticModelInput(PlatformDTO):
    name: str = Field(default='', max_length=200)
    definition: dict = Field(default_factory=dict)


class SemanticValidateInput(PlatformDTO):
    # When omitted the service validates the model's current revision.
    definition: dict | None = None


class QueryPrepareInput(PlatformDTO):
    sql: str | None = Field(default=None, max_length=20000)
    question: str | None = None
    table_names: list[str] = Field(default_factory=list)
    model_id: str | None = None
    semantic_model_id: str | None = None
    bind_params: dict = Field(default_factory=dict)
    review_required: bool = False
    idempotency_scope: str | None = Field(default=None, max_length=200)


class QueryApproveInput(PlatformDTO):
    approved_hash: str = Field(default='', max_length=64)
    decision_note: str | None = Field(default=None, max_length=2000)


class QueryRejectInput(PlatformDTO):
    decision_note: str | None = Field(default=None, max_length=2000)


class QueryExecuteInput(PlatformDTO):
    idempotency_key: str = Field(default='', max_length=200)


class ConnectorInput(PlatformDTO):
    name: str = Field(default='', max_length=200)
    base_url: str = Field(default='', max_length=1000)
    secret: str | None = Field(default=None, max_length=4096)
    allowed_read_operations: list[dict] = Field(default_factory=list)
    semantic_mapping: dict = Field(default_factory=dict)
    page_config: dict = Field(default_factory=dict)
    status: str = Field(default='ACTIVE', max_length=20)


class ConnectorInvokeInput(PlatformDTO):
    operation_key: str = Field(default='', max_length=200)
    params: dict = Field(default_factory=dict)


class CatalogTable(PlatformDTO):
    name: str
    source_name: str
    comment: str = ''
    column_count: int


class CatalogItem(PlatformDTO):
    datasource_id: str
    datasource_name: str
    db_type: str
    tables: list[CatalogTable]
