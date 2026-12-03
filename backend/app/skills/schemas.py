from typing import Any

from pydantic import ConfigDict, Field

from app.api.errors import PlatformDTO

ACTION_NAME_PATTERN = r'^[A-Za-z_][A-Za-z0-9_-]{0,63}$'


def _empty_object_schema() -> dict[str, Any]:
    return {'type': 'object', 'properties': {}, 'additionalProperties': False}


class SkillDTO(PlatformDTO):
    """Upstream ``AigcSkill`` shape; ``tags`` stays JSON text like agent ids."""

    id: str
    name: str
    title: str | None = None
    description: str | None = None
    version: str | None = None
    entry_file: str = 'SKILL.md'
    license: str | None = None
    tags: str = '[]'
    enabled: bool = True
    visibility: str = 'PRIVATE'
    file_count: int = 0
    package_size: int = 0
    oss_filename: str | None = None
    local_path: str | None = None
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class SkillInput(PlatformDTO):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    title: str | None = Field(default=None, max_length=200)
    description: str | None = None
    tags: str | list[str] | None = None
    enabled: bool | None = None
    visibility: str | None = Field(default=None, max_length=20)


class SkillFileInput(PlatformDTO):
    path: str = Field(min_length=1, max_length=1000)
    content: str = ''


class SkillActionInput(PlatformDTO):
    """One versioned action; the key set is closed to the five documented fields."""

    model_config = ConfigDict(extra='forbid')

    name: str = Field(min_length=1, max_length=64, pattern=ACTION_NAME_PATTERN)
    description: str = Field(default='', max_length=4000)
    input_schema: dict[str, Any] = Field(default_factory=_empty_object_schema)
    tool_ref: str = Field(min_length=1, max_length=200)
    approval_required: bool = False


class SkillActionDTO(PlatformDTO):
    name: str
    description: str = ''
    input_schema: dict[str, Any] = Field(default_factory=_empty_object_schema)
    tool_ref: str
    approval_required: bool = False


class SkillVersionInput(PlatformDTO):
    actions: list[SkillActionInput] = Field(default_factory=list, max_length=64)


class SkillVersionDTO(PlatformDTO):
    id: str
    skill_id: str
    version_no: int
    entry_file: str = 'SKILL.md'
    source: str = 'ZIP'
    actions: list[SkillActionDTO] = []
    create_time: int
