"""Skill tools exposed to the model: one function per bound, enabled skill.

A tool reads from the immutable version snapshot resolved for the run, so editing a skill
mid-run cannot change what the model already advertised. The tool name is derived from
the skill name and sanitized to the OpenAI function-name alphabet; collisions are
suffixed rather than silently dropped.
"""

from __future__ import annotations

import re

from app.api.errors import PlatformError
from app.auth.principal import Principal
from app.connectors.service import ConnectorService
from app.models.types import ToolSpec
from app.skills.entities import Skill, SkillVersion
from app.skills.service import SkillService, actions_list
from app.tools.registry import ToolRegistry
from app.tools.types import ToolDefinition

_INVALID = re.compile(r'[^a-zA-Z0-9_-]+')
MAX_NAME = 64


def skill_tool_name(raw: str) -> str:
    name = _INVALID.sub('-', (raw or '').strip().lower()).strip('-_')
    return (name or 'skill')[:MAX_NAME]


def _description(skill: Skill, version: SkillVersion) -> str:
    summary = (skill.description or skill.title or skill.name or '').strip()
    entry = version.entry_file or 'SKILL.md'
    return (
        f'{summary}\n这是一个技能文档工作区，入口文件为 {entry}。'
        '传入相对 path 读取指定文件或目录；省略 path 时读取入口文件。'
    )


def _executor(principal: Principal, service: SkillService, version_id: str):
    async def run(arguments: dict) -> str:
        path = arguments.get('path')
        if path is not None and not isinstance(path, str):
            raise PlatformError('SKILL_PATH_INVALID', 'path 必须是字符串', 400)
        return await service.read_skill_document(principal, version_id, path)

    return run


def build_skill_registry(
    principal: Principal, service: SkillService,
    pairs: list[tuple[Skill, SkillVersion]],
) -> ToolRegistry:
    definitions: list[ToolDefinition] = []
    used: set[str] = set()
    for skill, version in pairs:
        base = skill_tool_name(skill.name)
        name = base
        suffix = 2
        while name in used:
            tail = f'-{suffix}'
            name = base[: MAX_NAME - len(tail)] + tail
            suffix += 1
        used.add(name)
        definitions.append(ToolDefinition(
            spec=ToolSpec(
                name=name,
                description=_description(skill, version),
                parameters={
                    'type': 'object',
                    'properties': {
                        'path': {
                            'type': 'string',
                            'description': '技能工作区内的相对文件或目录路径',
                        },
                    },
                    'additionalProperties': False,
                },
            ),
            executor=_executor(principal, service, version.id),
        ))
    return ToolRegistry(definitions)


def build_action_registry(
    principal: Principal, connectors: ConnectorService,
    pairs: list[tuple[Skill, SkillVersion]],
) -> ToolRegistry:
    """Expose each skill version's immutable actions as callable tools.

    The action snapshot supplies the advertised schema; the executor re-resolves the
    ``toolRef`` on every call, so a deleted or revoked connector is rejected then rather
    than silently skipped here.
    """
    definitions: list[ToolDefinition] = []
    for _skill, version in pairs:
        for action in actions_list(version.actions_json):
            definitions.append(connectors.action_definition(
                principal,
                name=str(action.get('name') or ''),
                description=str(action.get('description') or ''),
                tool_ref=str(action.get('tool_ref') or ''),
                input_schema=action.get('input_schema') or {},
                approval_required=bool(action.get('approval_required')),
            ))
    return ToolRegistry(definitions)
