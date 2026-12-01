from pydantic import Field

from app.api.errors import PlatformDTO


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
