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
