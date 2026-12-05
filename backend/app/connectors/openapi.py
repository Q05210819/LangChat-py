"""Deterministic OpenAPI 3.x parsing, tool naming and input-schema projection.

Only JSON documents are accepted. A tool name is a pure function of the canonical
operation key, so two identical discoveries always produce identical names:

``conn__{slug}__{first 10 hex chars of sha256(canonical key)}``

The slug is derived from ``operationId`` (falling back to ``METHOD path``), sanitized to
``[A-Za-z0-9_]`` and truncated so the whole name stays within 64 characters. The digest is
never truncated, and a duplicate name is a hard error that asks the operator to rename the
operation explicitly; no random suffix is ever generated.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from app.api.errors import PlatformError

METHODS = ('get', 'put', 'post', 'delete', 'options', 'head', 'patch')
READ_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})
MAX_TOOL_NAME = 64
_PREFIX = 'conn__'
_SEPARATOR = '__'
_DIGEST_LEN = 10
MAX_SLUG = MAX_TOOL_NAME - len(_PREFIX) - len(_SEPARATOR) - _DIGEST_LEN
_INVALID = re.compile(r'[^A-Za-z0-9_]+')
_REPEATED = re.compile(r'_+')


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def normalize_path(path: str) -> str:
    """Collapse duplicate slashes and drop a trailing slash; keep parameter names."""
    if not isinstance(path, str) or not path.startswith('/'):
        raise PlatformError('CONNECTOR_SPEC_INVALID', 'OpenAPI path 必须以 / 开头', 400)
    normalized = re.sub(r'/+', '/', path)
    if len(normalized) > 1:
        normalized = normalized.rstrip('/') or '/'
    return normalized


def operation_key(method: str, path: str, operation_id: str | None) -> str:
    return f'{method.upper()} {normalize_path(path)}#{operation_id or ""}'


def _slug(operation_id: str | None, method: str, path: str) -> str:
    base = (operation_id or '').strip() or f'{method.upper()}_{normalize_path(path)}'
    slug = _REPEATED.sub('_', _INVALID.sub('_', base)).strip('_')
    if not slug:
        slug = 'op'
    if not (slug[0].isalpha() or slug[0] == '_'):
        # OpenAI function names cannot start with a digit.
        slug = f'op_{slug}'
    return slug[:MAX_SLUG] or 'op'


def operation_tool_name(method: str, path: str, operation_id: str | None) -> str:
    key = operation_key(method, path, operation_id)
    digest = sha256_text(key)[:_DIGEST_LEN]
    return f'{_PREFIX}{_slug(operation_id, method, path)}{_SEPARATOR}{digest}'


def _resolve_ref(spec: dict, node: Any, depth: int = 0) -> Any:
    """Resolve a local ``#/components/...`` reference; remote refs are rejected."""
    if depth > 16:
        raise PlatformError('CONNECTOR_SPEC_INVALID', 'OpenAPI $ref 嵌套过深', 400)
    if not isinstance(node, dict):
        return node
    ref = node.get('$ref')
    if not isinstance(ref, str):
        return node
    if not ref.startswith('#/'):
        raise PlatformError(
            'CONNECTOR_SPEC_INVALID', '只支持 OpenAPI 文档内本地 $ref', 400,
        )
    target: Any = spec
    for part in ref[2:].split('/'):
        if not isinstance(target, dict) or part not in target:
            raise PlatformError('CONNECTOR_SPEC_INVALID', f'无法解析 $ref {ref}', 400)
        target = target[part]
    merged = dict(target) if isinstance(target, dict) else {}
    for key, value in node.items():
        if key != '$ref':
            merged[key] = value
    return _resolve_ref(spec, merged, depth + 1)


def _json_schema(spec: dict, raw: Any) -> dict:
    schema = _resolve_ref(spec, raw)
    if not isinstance(schema, dict):
        return {'type': 'object'}
    # Keep the advertised shape simple and JSON-only; annotations are preserved.
    result = dict(schema)
    if 'properties' in result and isinstance(result['properties'], dict):
        result['properties'] = {
            name: _json_schema(spec, value)
            for name, value in result['properties'].items()
        }
    if 'items' in result:
        result['items'] = _json_schema(spec, result['items'])
    for key in ('allOf', 'anyOf', 'oneOf'):
        if isinstance(result.get(key), list):
            result[key] = [_json_schema(spec, item) for item in result[key]]
    return result


def build_input_schema(spec: dict, operation: dict) -> dict:
    """Flatten path/query parameters and an object JSON body into one object schema."""
    properties: dict[str, dict] = {}
    required: list[str] = []
    for raw in operation.get('parameters') or []:
        parameter = _resolve_ref(spec, raw)
        if not isinstance(parameter, dict):
            continue
        location = parameter.get('in')
        name = parameter.get('name')
        if location not in ('path', 'query') or not isinstance(name, str) or not name:
            # Header/cookie parameters are never model-controlled.
            continue
        if name in properties:
            raise PlatformError(
                'CONNECTOR_SPEC_INVALID', f'参数名重复: {name}', 400,
            )
        schema = _json_schema(spec, parameter.get('schema') or {})
        if parameter.get('description') and 'description' not in schema:
            schema['description'] = parameter['description']
        properties[name] = schema
        if parameter.get('required') or location == 'path':
            required.append(name)

    body = _resolve_ref(spec, operation.get('requestBody') or {})
    if isinstance(body, dict):
        content = body.get('content') or {}
        media = content.get('application/json') if isinstance(content, dict) else None
        if isinstance(media, dict):
            schema = _json_schema(spec, media.get('schema') or {})
            if schema.get('type') == 'object' or 'properties' in schema:
                body_properties = schema.get('properties') or {}
                for name, value in body_properties.items():
                    if name in properties:
                        raise PlatformError(
                            'CONNECTOR_SPEC_INVALID', f'参数名重复: {name}', 400,
                        )
                    properties[name] = value
                required.extend(
                    name for name in (schema.get('required') or [])
                    if isinstance(name, str) and name not in required
                )
            else:
                properties['body'] = schema
                if body.get('required'):
                    required.append('body')

    return {
        'type': 'object',
        'properties': properties,
        'required': sorted(set(required)),
        'additionalProperties': False,
    }


@dataclass(frozen=True)
class ParsedOperation:
    operation_key: str
    operation_id: str | None
    http_method: str
    path: str
    tool_name: str
    schema_hash: str
    input_schema: dict
    side_effect_class: str


TOOL_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_-]{0,63}$')


def _explicit_name(key: str, value: str | None) -> str:
    if value is None:
        return ''
    name = value.strip()
    if not TOOL_NAME_RE.match(name):
        raise PlatformError(
            'CONNECTOR_TOOL_NAME_INVALID',
            f'operation {key} 的工具名不合法（需匹配 [A-Za-z_][A-Za-z0-9_-]{{0,63}}）', 400,
        )
    return name


def _spec_document(raw: str | dict) -> dict:
    if isinstance(raw, str):
        try:
            document = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PlatformError(
                'CONNECTOR_SPEC_INVALID', 'OpenAPI 文档不是合法 JSON', 400,
            ) from exc
    else:
        document = raw
    if not isinstance(document, dict):
        raise PlatformError('CONNECTOR_SPEC_INVALID', 'OpenAPI 文档必须是对象', 400)
    version = document.get('openapi')
    if not isinstance(version, str) or not version.startswith('3.'):
        raise PlatformError('CONNECTOR_SPEC_INVALID', '只支持 OpenAPI 3.x', 400)
    if not isinstance(document.get('paths'), dict):
        raise PlatformError('CONNECTOR_SPEC_INVALID', 'OpenAPI 文档缺少 paths', 400)
    return document


def parse_operations(
    raw: str | dict, explicit_names: dict[str, str] | None = None,
) -> list[ParsedOperation]:
    """Parse operations; ``explicit_names`` maps operationKey to an operator-chosen name."""
    document = _spec_document(raw)
    explicit_names = explicit_names or {}
    parsed: list[ParsedOperation] = []
    names: dict[str, str] = {}
    for path, item in document['paths'].items():
        if not isinstance(item, dict):
            raise PlatformError('CONNECTOR_SPEC_INVALID', 'path item 必须是对象', 400)
        path_item = _resolve_ref(document, item)
        for method in METHODS:
            operation = path_item.get(method) if isinstance(path_item, dict) else None
            if operation is None:
                continue
            if not isinstance(operation, dict):
                raise PlatformError(
                    'CONNECTOR_SPEC_INVALID', f'{method.upper()} {path} 定义不合法', 400,
                )
            operation_id = operation.get('operationId')
            if operation_id is not None and not isinstance(operation_id, str):
                raise PlatformError('CONNECTOR_SPEC_INVALID', 'operationId 必须是字符串', 400)
            key = operation_key(method, path, operation_id)
            name = _explicit_name(key, explicit_names.get(key)) or operation_tool_name(
                method, path, operation_id,
            )
            if name in names:
                raise PlatformError(
                    'CONNECTOR_TOOL_NAME_CONFLICT',
                    f'工具名冲突：{key} 与 {names[name]}；请显式改名后重试',
                    409,
                )
            names[name] = key
            input_schema = build_input_schema(document, operation)
            parsed.append(ParsedOperation(
                operation_key=key,
                operation_id=operation_id,
                http_method=method.upper(),
                path=normalize_path(path),
                tool_name=name,
                schema_hash=sha256_text(canonical_json(input_schema)),
                input_schema=input_schema,
                side_effect_class='READ' if method.upper() in READ_METHODS else 'WRITE',
            ))
    if not parsed:
        raise PlatformError('CONNECTOR_SPEC_INVALID', 'OpenAPI 文档没有可用 operation', 400)
    return parsed


@dataclass(frozen=True)
class RequestLayout:
    """How a discovered operation's flat argument object maps onto the wire request."""

    path_params: frozenset[str]
    query_params: frozenset[str]
    body_properties: frozenset[str]
    raw_body_key: str | None = None


def request_layout(raw: str | dict, key: str) -> RequestLayout:
    """Re-read the *stored* spec snapshot; the remote document is never trusted at runtime."""
    document = _spec_document(raw)
    for path, item in document['paths'].items():
        if not isinstance(item, dict):
            continue
        path_item = _resolve_ref(document, item)
        if not isinstance(path_item, dict):
            continue
        for method in METHODS:
            operation = path_item.get(method)
            if not isinstance(operation, dict):
                continue
            operation_id = operation.get('operationId')
            if operation_key(method, path, operation_id) != key:
                continue
            path_params: set[str] = set()
            query_params: set[str] = set()
            for raw_parameter in operation.get('parameters') or []:
                parameter = _resolve_ref(document, raw_parameter)
                if not isinstance(parameter, dict):
                    continue
                location = parameter.get('in')
                name = parameter.get('name')
                if not isinstance(name, str) or not name:
                    continue
                if location == 'path':
                    path_params.add(name)
                elif location == 'query':
                    query_params.add(name)
            body_properties: set[str] = set()
            raw_body_key = None
            body = _resolve_ref(document, operation.get('requestBody') or {})
            content = body.get('content') if isinstance(body, dict) else None
            media = content.get('application/json') if isinstance(content, dict) else None
            if isinstance(media, dict):
                schema = _json_schema(document, media.get('schema') or {})
                if schema.get('type') == 'object' or 'properties' in schema:
                    body_properties = {
                        name for name in (schema.get('properties') or {})
                        if isinstance(name, str)
                    }
                else:
                    raw_body_key = 'body'
            return RequestLayout(
                path_params=frozenset(path_params),
                query_params=frozenset(query_params),
                body_properties=frozenset(body_properties),
                raw_body_key=raw_body_key,
            )
    raise PlatformError(
        'CONNECTOR_OPERATION_NOT_FOUND', f'当前快照中不存在 operation {key}', 404,
    )


def spec_hash(document: dict) -> str:
    return sha256_text(canonical_json(document))


def validate_url(
    value: str, *, schemes: tuple[str, ...] = ('http', 'https'), label: str = 'URL',
    scheme_label: str | None = None,
) -> str:
    """Only absolute URLs with an allowed scheme and no embedded secrets are accepted.

    Userinfo (``user:pass@host``), query strings and fragments are rejected everywhere:
    credentials belong in the credential store, never in a stored endpoint.
    """
    parsed = urlsplit((value or '').strip())
    allowed = scheme_label or '/'.join(schemes)
    if parsed.scheme not in schemes or not parsed.hostname:
        raise PlatformError(
            'CONNECTOR_URL_INVALID', f'{label} 必须是 {allowed} 绝对地址', 400,
        )
    if parsed.username or parsed.password:
        raise PlatformError('CONNECTOR_URL_INVALID', f'{label} 不能包含内嵌凭据', 400)
    if parsed.query or parsed.fragment:
        raise PlatformError(
            'CONNECTOR_URL_INVALID', f'{label} 不能包含 query/fragment', 400,
        )
    return value.strip().rstrip('/')


def validate_base_url(value: str) -> str:
    """Only absolute http(s) URLs without embedded credentials are accepted."""
    return validate_url(value, schemes=('http', 'https'), label='baseUrl',
                        scheme_label='http(s)')
