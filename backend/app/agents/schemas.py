from typing import Any

from pydantic import Field

from app.api.errors import PlatformDTO


class AgentDTO(PlatformDTO):
    """Upstream ``AigcAgent`` shape. ``knowledgeIds``/``skillIds``/``mcpIds`` stay JSON text."""

    id: str
    agent_name: str
    description: str | None = None
    avatar: str | None = None
    status: str = 'DRAFT'
    visibility: str = 'PRIVATE'
    app_type: str = 'CHAT'
    workflow_revision_id: str | None = None
    system_prompt: str = ''
    reasoning_model_id: str | None = None
    knowledge_ids: str = '[]'
    skill_ids: str = '[]'
    mcp_ids: str = '[]'
    model_config_json: str = ''
    welcome_message: str | None = None
    default_suggestions: str | None = None
    enable_auto_suggestion: bool = False
    tags: str | None = None
    meta_json: str | None = None
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class AgentInput(PlatformDTO):
    """Partial payload; ``agentName`` is required when creating."""

    agent_name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=500)
    avatar: str | None = Field(default=None, max_length=500)
    status: str | None = Field(default=None, max_length=20)
    visibility: str | None = Field(default=None, max_length=20)
    app_type: str | None = Field(default=None, max_length=20)
    workflow_revision_id: str | None = Field(default=None, max_length=50)
    # Transient: when set, the created agent embeds the prompt template revision it was
    # instantiated from. Never persisted as an Agent column; recorded in the revision.
    template_revision_id: str | None = Field(default=None, max_length=50)
    system_prompt: str | None = None
    reasoning_model_id: str | None = Field(default=None, max_length=50)
    knowledge_ids: str | list[str] | None = None
    skill_ids: str | list[str] | None = None
    mcp_ids: str | list[str] | None = None
    model_config_json: str | dict[str, Any] | None = None
    welcome_message: str | None = None
    default_suggestions: str | None = None
    enable_auto_suggestion: bool | None = None
    tags: str | None = None
    meta_json: str | dict[str, Any] | None = None
