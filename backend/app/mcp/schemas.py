from pydantic import Field

from app.api.errors import PlatformDTO

TRANSPORTS = frozenset({'HTTP', 'SSE', 'STDIO', 'DOCKER'})


class McpDTO(PlatformDTO):
    """Upstream ``AigcMcp`` shape. ``headers``/``tags`` stay JSON text."""

    id: str
    uuid: str | None = None
    name: str
    description: str | None = None
    transport: str = 'HTTP'
    sse_url: str | None = None
    headers: str | None = None
    mcp_json: str | None = None
    docker_image: str | None = None
    docker_host: str | None = None
    site_url: str | None = None
    cover_url: str | None = None
    tags: str | None = None
    authorized: bool = False
    timeout: int | None = None
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class McpInput(PlatformDTO):
    """Partial payload; ``name`` is required when creating."""

    uuid: str | None = Field(default=None, max_length=100)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    transport: str | None = Field(default=None, max_length=20)
    sse_url: str | None = Field(default=None, max_length=1000)
    headers: str | dict[str, str] | None = None
    mcp_json: str | dict | None = None
    docker_image: str | None = Field(default=None, max_length=500)
    docker_host: str | None = Field(default=None, max_length=500)
    site_url: str | None = Field(default=None, max_length=1000)
    cover_url: str | None = Field(default=None, max_length=1000)
    tags: str | list[str] | None = None
    authorized: bool | None = None
    timeout: int | None = Field(default=None, gt=0, le=600)
