"""Document parsing modes: BUILTIN, DOCLING and AUTO, plus legacy Office conversion.

Docling is a controlled HTTP upstream (``httpx.MockTransport``); LibreOffice is never
executed here — conversion argv/output handling is exercised through an injected runner.
The point is that a configured-but-broken parser never silently produces an empty
document.
"""

import io
import zipfile
from pathlib import Path

import httpx
import pytest

from app.api.errors import PlatformError
from app.files.s3 import S3Storage
from app.files.storage import LocalStorage
from app.knowledge.docling import (
    convert_legacy_office,
    materialize_stored_object,
    parse_stored_document,
)
from app.knowledge.parsers import ParseOptions, parse_document
from app.settings import Settings


def parser_settings(**overrides) -> Settings:
    values = {
        '_env_file': None,
        'database_url': 'sqlite+aiosqlite:///:memory:',
        'document_parser': 'BUILTIN',
        'docling_url': '',
        'docling_api_key': None,
        'docling_timeout_seconds': 5,
        'office_converter_command': '',
        'office_conversion_timeout_seconds': 5,
    }
    values.update(overrides)
    return Settings(**values)


def make_docx(paragraphs: list[str]) -> bytes:
    body = ''.join(
        f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>' for text in paragraphs
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            'word/document.xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/'
            f'2006/main"><w:body>{body}</w:body></w:document>',
        )
    return buffer.getvalue()


async def store(storage: LocalStorage, filename: str, data: bytes) -> str:
    key = storage.new_object_key(filename)
    await storage.write(key, _chunks(data), max_bytes=1024 * 1024)
    return key


async def _chunks(data: bytes):
    yield data


def docling_settings(**overrides) -> Settings:
    values = {'docling_url': 'http://docling.test', 'docling_api_key': 'docling-key'}
    values.update(overrides)
    return parser_settings(**values)


def docling_client(handler):
    return lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), timeout=5,
    )


async def test_builtin_mode_parses_the_stored_object_without_external_calls(tmp_path):
    calls: list[str] = []

    def handler(incoming: httpx.Request) -> httpx.Response:
        calls.append(str(incoming.url))
        return httpx.Response(500)

    root = tmp_path / 'files'
    root.mkdir()
    storage = LocalStorage(root)
    key = await store(storage, '笔记.txt', '第一段\n\n第二段'.encode())

    parsed = await parse_stored_document(
        parser_settings(document_parser='BUILTIN', docling_url='http://docling.test'),
        storage, object_key=key, filename='笔记.txt',
        client_factory=docling_client(handler),
    )

    assert parsed.parser_name == 'builtin-text'
    assert parsed.title == '笔记'
    assert [block.text for block in parsed.blocks] == ['第一段', '第二段']
    assert calls == []


async def test_docling_mode_uploads_the_file_and_maps_markdown(tmp_path):
    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen['request'] = incoming
        seen['content'] = incoming.content
        return httpx.Response(200, json={
            'document': {'md_content': '# 标题\n\n正文内容\n\n- 条目'},
            'status': 'success',
        })

    root = tmp_path / 'files'
    root.mkdir()
    storage = LocalStorage(root)
    key = await store(storage, 'notes.txt', '原始文本'.encode())

    parsed = await parse_stored_document(
        docling_settings(document_parser='DOCLING'),
        storage, object_key=key, filename='notes.txt',
        options=ParseOptions(chunk_size=100, overlap=0),
        client_factory=docling_client(handler),
    )

    request = seen['request']
    assert request.method == 'POST'
    assert request.url.path == '/v1/convert/file'
    assert request.headers['x-api-key'] == 'docling-key'
    assert 'multipart/form-data' in request.headers['content-type']
    assert b'name="files"; filename="notes.txt"' in seen['content']
    assert parsed.parser_name == 'docling'
    assert parsed.title == 'notes'
    assert [block.text for block in parsed.blocks] == ['# 标题', '正文内容', '- 条目']


async def test_docling_mode_without_a_url_fails_before_parsing(tmp_path):
    root = tmp_path / 'files'
    root.mkdir()
    storage = LocalStorage(root)
    key = await store(storage, 'notes.txt', b'text')

    with pytest.raises(PlatformError) as error:
        await parse_stored_document(
            parser_settings(document_parser='DOCLING'),
            storage, object_key=key, filename='notes.txt',
        )
    assert error.value.code == 'DOCLING_NOT_CONFIGURED'
    assert error.value.http_status == 503


@pytest.mark.parametrize(('payload', 'code'), [
    ({'document': {'md_content': '   '}, 'status': 'success'}, 'DOC_NO_TEXT'),
    ({'document': {}, 'status': 'success'}, 'DOCLING_INVALID_RESPONSE'),
    ({'error': 'boom'}, 'DOCLING_INVALID_RESPONSE'),
])
async def test_docling_mode_never_returns_an_empty_or_malformed_document(
    tmp_path, payload, code,
):
    root = tmp_path / 'files'
    root.mkdir()
    storage = LocalStorage(root)
    key = await store(storage, 'notes.txt', b'text')

    def handler(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with pytest.raises(PlatformError) as error:
        await parse_stored_document(
            docling_settings(document_parser='DOCLING'),
            storage, object_key=key, filename='notes.txt',
            client_factory=docling_client(handler),
        )
    assert error.value.code == code


@pytest.mark.parametrize(('status', 'code', 'http_status'), [
    (401, 'DOCLING_AUTH_FAILED', 502),
    (403, 'DOCLING_AUTH_FAILED', 502),
    (429, 'DOCLING_RATE_LIMITED', 429),
    (500, 'DOCLING_UPSTREAM_ERROR', 502),
])
async def test_docling_http_errors_are_mapped_without_echoing_the_body(
    tmp_path, status, code, http_status,
):
    root = tmp_path / 'files'
    root.mkdir()
    storage = LocalStorage(root)
    key = await store(storage, 'notes.txt', b'text')

    def handler(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={'error': 'docling-key'})

    with pytest.raises(PlatformError) as error:
        await parse_stored_document(
            docling_settings(document_parser='DOCLING'),
            storage, object_key=key, filename='notes.txt',
            client_factory=docling_client(handler),
        )
    assert error.value.code == code
    assert error.value.http_status == http_status
    assert 'docling-key' not in error.value.message


async def test_docling_timeout_is_explicit(tmp_path):
    root = tmp_path / 'files'
    root.mkdir()
    storage = LocalStorage(root)
    key = await store(storage, 'notes.txt', b'text')

    def handler(incoming: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout('slow', request=incoming)

    with pytest.raises(PlatformError) as error:
        await parse_stored_document(
            docling_settings(document_parser='DOCLING'),
            storage, object_key=key, filename='notes.txt',
            client_factory=docling_client(handler),
        )
    assert error.value.code == 'DOCLING_TIMEOUT'
    assert error.value.http_status == 504


async def test_auto_falls_back_to_builtin_with_an_explicit_warning(tmp_path):
    root = tmp_path / 'files'
    root.mkdir()
    storage = LocalStorage(root)
    key = await store(storage, 'notes.txt', '备用文本'.encode())

    def handler(incoming: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('refused', request=incoming)

    parsed = await parse_stored_document(
        docling_settings(document_parser='AUTO'),
        storage, object_key=key, filename='notes.txt',
        client_factory=docling_client(handler),
    )

    assert parsed.parser_name == 'builtin-text'
    assert parsed.blocks[0].text == '备用文本'
    assert any(warning.startswith('DOCLING_FALLBACK: DOCLING_UNAVAILABLE')
               for warning in parsed.warnings)


async def test_auto_does_not_hide_bad_docling_credentials(tmp_path):
    root = tmp_path / 'files'
    root.mkdir()
    storage = LocalStorage(root)
    key = await store(storage, 'notes.txt', 'text'.encode())

    def handler(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    with pytest.raises(PlatformError) as error:
        await parse_stored_document(
            docling_settings(document_parser='AUTO'),
            storage, object_key=key, filename='notes.txt',
            client_factory=docling_client(handler),
        )
    assert error.value.code == 'DOCLING_AUTH_FAILED'


async def test_legacy_office_requires_a_configured_converter(tmp_path):
    root = tmp_path / 'files'
    root.mkdir()
    storage = LocalStorage(root)
    key = await store(storage, 'legacy.doc', b'\xd0\xcf\x11\xe0fake')

    with pytest.raises(PlatformError) as error:
        await parse_stored_document(
            parser_settings(office_converter_command=''),
            storage, object_key=key, filename='legacy.doc',
        )
    assert error.value.code == 'DOC_CONVERTER_UNAVAILABLE'
    assert error.value.http_status == 503


async def test_legacy_office_conversion_uses_headless_office_and_parses_the_output(tmp_path):
    source = tmp_path / 'legacy.doc'
    source.write_bytes(b'\xd0\xcf\x11\xe0fake')
    calls: list[list[str]] = []

    async def runner(argv: list[str]) -> int:
        calls.append(argv)
        target = Path(argv[argv.index('--outdir') + 1]) / 'legacy.docx'
        target.write_bytes(make_docx(['转换后的正文']))
        return 0

    converted = await convert_legacy_office(
        source, command='soffice --norestore', timeout_seconds=5, runner=runner,
    )

    argv = calls[0]
    assert argv[0:2] == ['soffice', '--norestore']
    assert '--headless' in argv
    assert argv[argv.index('--convert-to') + 1] == 'docx'
    assert argv[-1] == str(source)
    assert converted.suffix == '.docx'
    parsed = parse_document(converted)
    assert parsed.parser_name == 'builtin-docx'
    assert parsed.blocks[0].text == '转换后的正文'


@pytest.mark.parametrize('exit_code', [0, 1])
async def test_legacy_office_conversion_failure_is_never_silent(tmp_path, exit_code):
    source = tmp_path / 'legacy.doc'
    source.write_bytes(b'\xd0\xcf\x11\xe0fake')

    async def runner(argv: list[str]) -> int:
        return exit_code

    with pytest.raises(PlatformError) as error:
        await convert_legacy_office(
            source, command='soffice', timeout_seconds=5, runner=runner,
        )
    assert error.value.code == 'DOC_CONVERSION_FAILED'


async def test_remote_storage_object_is_materialized_with_its_original_suffix(tmp_path):
    data = make_docx(['远端文档'])

    def handler(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=data)

    storage = S3Storage(
        endpoint='http://minio.test:9000', bucket='docs', region='us-east-1',
        access_key='AKIAIOSFODNN7EXAMPLE', secret_key='secret',
        sync_client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(handler), timeout=5,
        ),
    )

    async with materialize_stored_object(storage, 'abc_远端.docx', '远端.docx') as path:
        assert path.suffix == '.docx'
        assert path.name == '远端.docx'
        parsed = parse_document(path)
        assert parsed.parser_name == 'builtin-docx'
        assert parsed.blocks[0].text == '远端文档'
    assert not path.exists()
