from typing import Any

from pydantic import Field

from app.api.errors import PlatformDTO


class ModelDTO(PlatformDTO):
    """Upstream ``AigcModel`` shape. Credentials are never returned in plaintext."""

    id: str
    name: str
    type: str
    provider: str
    model: str
    max_token: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    timeout: int | None = None
    base_url: str | None = None
    endpoint: str | None = None
    config_json: dict[str, Any] = {}
    api_key: str = ''
    secret_key: str = ''
    billing_type: str = 'TOKEN'
    input_price: float = 0
    output_price: float = 0
    times_price: float = 0
    context_window: int | None = None
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class ModelInput(PlatformDTO):
    """Partial payload; required fields are enforced when creating."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    type: str | None = Field(default=None, min_length=1, max_length=20)
    provider: str | None = Field(default=None, min_length=1, max_length=50)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    max_token: int | None = Field(default=None, gt=0)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    timeout: int | None = Field(default=None, gt=0, le=600)
    base_url: str | None = Field(default=None, max_length=500)
    endpoint: str | None = Field(default=None, max_length=500)
    config_json: dict[str, Any] | None = None
    api_key: str | None = Field(default=None, max_length=4096)
    secret_key: str | None = Field(default=None, max_length=4096)
    billing_type: str | None = Field(default=None, max_length=20)
    input_price: float | None = Field(default=None, ge=0)
    output_price: float | None = Field(default=None, ge=0)
    times_price: float | None = Field(default=None, ge=0)
    context_window: int | None = Field(default=None, gt=0)
