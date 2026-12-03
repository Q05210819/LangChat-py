"""Agent Card parsing for the pinned A2A v1.0 HTTP+JSON binding.

Only the fields M3 needs are interpreted. The card is stored as a canonical snapshot plus
its hash so a later remote edit cannot silently change the advertised skills; discovery is
an explicit operator action.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from app.api.errors import PlatformError
from app.connectors.openapi import canonical_json, sha256_text

SUPPORTED_VERSIONS = frozenset({'1.0', '1.0.0'})


@dataclass(frozen=True)
class AgentSkill:
    id: str
    name: str
    description: str = ''
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentCard:
    name: str
    description: str
    url: str
    version: str
    protocol_version: str
    skills: tuple[AgentSkill, ...]
    document: dict[str, Any]
    card_hash: str


def _invalid(message: str) -> PlatformError:
    return PlatformError('A2A_CARD_INVALID', message, 400)


def _absolute_http(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f'Agent Card 缺少 {field}')
    parsed = urlsplit(value.strip())
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise _invalid(f'Agent Card {field} 必须是 http(s) 绝对地址')
    if parsed.username or parsed.password:
        raise _invalid(f'Agent Card {field} 不能包含内嵌凭据')
    return value.strip()


def parse_agent_card(raw: bytes | str | dict[str, Any]) -> AgentCard:
    if isinstance(raw, bytes):
        try:
            document = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _invalid('Agent Card 不是合法 JSON') from exc
    elif isinstance(raw, str):
        try:
            document = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise _invalid('Agent Card 不是合法 JSON') from exc
    else:
        document = raw
    if not isinstance(document, dict):
        raise _invalid('Agent Card 必须是对象')

    name = document.get('name')
    if not isinstance(name, str) or not name.strip():
        raise _invalid('Agent Card 缺少 name')
    url = _absolute_http(document.get('url'), 'url')
    version = document.get('version')
    if version is not None and not isinstance(version, str):
        raise _invalid('Agent Card version 必须是字符串')
    protocol_version = document.get('protocolVersion', document.get('protocol_version'))
    if not isinstance(protocol_version, str) or not protocol_version.strip():
        raise _invalid('Agent Card 缺少 protocolVersion')
    protocol_version = protocol_version.strip()
    if protocol_version not in SUPPORTED_VERSIONS:
        raise PlatformError(
            'A2A_VERSION_UNSUPPORTED',
            f'不支持的 A2A 协议版本 {protocol_version}', 400,
        )

    raw_skills = document.get('skills')
    if not isinstance(raw_skills, list):
        raise _invalid('Agent Card 缺少 skills')
    skills: list[AgentSkill] = []
    seen: set[str] = set()
    for item in raw_skills:
        if not isinstance(item, dict):
            raise _invalid('Agent Card skill 必须是对象')
        skill_id = item.get('id')
        skill_name = item.get('name')
        if not isinstance(skill_id, str) or not skill_id.strip():
            raise _invalid('Agent Card skill 缺少 id')
        if not isinstance(skill_name, str) or not skill_name.strip():
            raise _invalid(f'Agent Card skill {skill_id} 缺少 name')
        skill_id = skill_id.strip()
        if skill_id in seen:
            raise _invalid(f'Agent Card skill id 重复: {skill_id}')
        seen.add(skill_id)
        tags = item.get('tags')
        skills.append(AgentSkill(
            id=skill_id,
            name=skill_name.strip(),
            description=str(item.get('description') or ''),
            tags=tuple(str(tag) for tag in tags) if isinstance(tags, list) else (),
        ))

    description = document.get('description')
    return AgentCard(
        name=name.strip(),
        description=str(description or ''),
        url=url,
        version=version or '',
        protocol_version=protocol_version,
        skills=tuple(skills),
        document=document,
        card_hash=sha256_text(canonical_json(document)),
    )


def validate_allowed_skills(card: AgentCard, allowed: list[str]) -> list[AgentSkill]:
    """Return the explicitly allowed skills; an unknown id is a configuration error."""
    if not allowed:
        raise PlatformError('A2A_SKILL_NOT_ALLOWED', '必须至少允许一个 A2A skill', 400)
    known = {skill.id: skill for skill in card.skills}
    result: list[AgentSkill] = []
    for skill_id in dict.fromkeys(allowed):
        skill = known.get(skill_id)
        if skill is None:
            raise PlatformError(
                'A2A_SKILL_NOT_FOUND', f'Agent Card 中没有 skill {skill_id}', 400,
            )
        result.append(skill)
    return result
