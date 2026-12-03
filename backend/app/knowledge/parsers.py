"""Built-in document parsers with no external services.

Text, Markdown and CSV use the standard library; DOCX/XLSX/PPTX are OOXML zip containers
read with ``zipfile`` + ``ElementTree``; PDF uses ``pypdf``. Every parser reports source
locations so segments can be traced back to a page, row, sheet or slide. Inputs that
contain no text (for example a scanned PDF) or cannot be parsed fail loudly instead of
producing an empty, apparently-indexed document.
"""

import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from pypdf import PdfReader

from app.api.errors import PlatformError

PARSER_VERSION = '1'

WORD_NS = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
SHEET_NS = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
REL_NS = '{http://schemas.openxmlformats.org/package/2006/relationships}'
DRAWING_NS = '{http://schemas.openxmlformats.org/drawingml/2006/main}'

TEXT_EXTENSIONS = frozenset({'txt', 'text', 'log'})
MARKDOWN_EXTENSIONS = frozenset({'md', 'markdown'})


@dataclass(frozen=True)
class ParseOptions:
    """Parsing limits; chunking values are accepted here for one shared call shape."""

    chunk_size: int = 800
    overlap: int = 100
    max_chars: int = 4_000_000


@dataclass(frozen=True)
class ParsedBlock:
    text: str
    source: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ParsedDocument:
    title: str
    blocks: list[ParsedBlock]
    parser_name: str
    parser_version: str = PARSER_VERSION
    warnings: list[str] = field(default_factory=list)


def _decode(data: bytes) -> str:
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', errors='replace')


def _text_blocks(text: str) -> list[ParsedBlock]:
    blocks: list[ParsedBlock] = []
    lines: list[str] = []
    start = 0
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip():
            if not lines:
                start = number
            lines.append(line)
        elif lines:
            blocks.append(ParsedBlock('\n'.join(lines), {'line': start}))
            lines = []
    if lines:
        blocks.append(ParsedBlock('\n'.join(lines), {'line': start}))
    return blocks


def _csv_blocks(text: str) -> list[ParsedBlock]:
    blocks: list[ParsedBlock] = []
    reader = csv.reader(io.StringIO(text))
    for number, row in enumerate(reader, 1):
        joined = '\t'.join(cell.strip() for cell in row)
        if joined.strip():
            blocks.append(ParsedBlock(joined, {'row': number}))
    return blocks


def _pdf_blocks(path: Path) -> list[ParsedBlock]:
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        raise PlatformError('DOC_PARSE_FAILED', 'PDF 已加密，无法解析')
    blocks: list[ParsedBlock] = []
    for number, page in enumerate(reader.pages, 1):
        text = (page.extract_text() or '').strip()
        if text:
            blocks.append(ParsedBlock(text, {'page': number}))
    return blocks


def _zip_member(archive: zipfile.ZipFile, name: str) -> bytes:
    try:
        return archive.read(name)
    except KeyError as exc:
        raise PlatformError('DOC_PARSE_FAILED', f'文档缺少 {name}') from exc


def _xml(data: bytes) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise PlatformError('DOC_PARSE_FAILED', '文档 XML 结构损坏') from exc


def _docx_blocks(path: Path) -> list[ParsedBlock]:
    with zipfile.ZipFile(path) as archive:
        root = _xml(_zip_member(archive, 'word/document.xml'))
    blocks: list[ParsedBlock] = []
    for number, paragraph in enumerate(root.iter(f'{WORD_NS}p'), 1):
        text = ''.join(node.text or '' for node in paragraph.iter(f'{WORD_NS}t'))
        if text.strip():
            blocks.append(ParsedBlock(text, {'paragraph': number}))
    return blocks


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        root = _xml(archive.read('xl/sharedStrings.xml'))
    except KeyError:
        return []
    return [
        ''.join(node.text or '' for node in item.iter(f'{SHEET_NS}t'))
        for item in root.iter(f'{SHEET_NS}si')
    ]


def _sheet_targets(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
    workbook = _xml(_zip_member(archive, 'xl/workbook.xml'))
    targets: dict[str, str] = {}
    try:
        rels = _xml(archive.read('xl/_rels/workbook.xml.rels'))
        for relation in rels.iter(f'{REL_NS}Relationship'):
            targets[relation.get('Id') or ''] = relation.get('Target') or ''
    except KeyError:
        pass
    sheets: list[tuple[str, str]] = []
    for sheet in workbook.iter(f'{SHEET_NS}sheet'):
        relation_id = sheet.get('{http://schemas.openxmlformats.org/officeDocument/'
                                '2006/relationships}id') or ''
        target = targets.get(relation_id, '')
        target = target.lstrip('/')
        if target and not target.startswith('xl/'):
            target = f'xl/{target}'
        sheets.append((sheet.get('name') or 'Sheet', target))
    return sheets


def _cell_text(cell: ElementTree.Element, shared: list[str]) -> str:
    kind = cell.get('t') or ''
    if kind == 'inlineStr':
        return ''.join(node.text or '' for node in cell.iter(f'{SHEET_NS}t'))
    value = cell.find(f'{SHEET_NS}v')
    if value is None or value.text is None:
        return ''
    if kind == 's':
        try:
            return shared[int(value.text)]
        except (ValueError, IndexError):
            return ''
    return value.text


def _xlsx_blocks(path: Path) -> list[ParsedBlock]:
    blocks: list[ParsedBlock] = []
    with zipfile.ZipFile(path) as archive:
        shared = _shared_strings(archive)
        for sheet_name, target in _sheet_targets(archive):
            if not target:
                continue
            root = _xml(_zip_member(archive, target))
            sheet_data = root.find(f'{SHEET_NS}sheetData')
            if sheet_data is None:
                continue
            for row in sheet_data.iter(f'{SHEET_NS}row'):
                text = '\t'.join(_cell_text(cell, shared)
                                 for cell in row.iter(f'{SHEET_NS}c'))
                if text.strip():
                    number = int(row.get('r') or 0) or None
                    source = {'sheet': sheet_name}
                    if number:
                        source['row'] = number
                    blocks.append(ParsedBlock(text, source))
    return blocks


def _pptx_blocks(path: Path) -> list[ParsedBlock]:
    with zipfile.ZipFile(path) as archive:
        names = [
            name for name in archive.namelist()
            if re.fullmatch(r'ppt/slides/slide\d+\.xml', name)
        ]
        names.sort(key=lambda name: int(re.findall(r'\d+', name)[-1]))
        blocks: list[ParsedBlock] = []
        for number, name in enumerate(names, 1):
            root = _xml(archive.read(name))
            for paragraph in root.iter(f'{DRAWING_NS}p'):
                text = ''.join(node.text or '' for node in paragraph.iter(f'{DRAWING_NS}t'))
                if text.strip():
                    blocks.append(ParsedBlock(text, {'slide': number}))
    return blocks


def _parse(path: Path) -> tuple[str, list[ParsedBlock]]:
    suffix = path.suffix.lower().lstrip('.')
    if suffix in TEXT_EXTENSIONS:
        return 'builtin-text', _text_blocks(_decode(path.read_bytes()))
    if suffix in MARKDOWN_EXTENSIONS:
        return 'builtin-markdown', _text_blocks(_decode(path.read_bytes()))
    if suffix == 'csv':
        return 'builtin-csv', _csv_blocks(_decode(path.read_bytes()))
    if suffix == 'pdf':
        return 'builtin-pdf', _pdf_blocks(path)
    if suffix == 'docx':
        return 'builtin-docx', _docx_blocks(path)
    if suffix == 'xlsx':
        return 'builtin-xlsx', _xlsx_blocks(path)
    if suffix == 'pptx':
        return 'builtin-pptx', _pptx_blocks(path)
    raise PlatformError('DOC_PARSE_UNSUPPORTED', f'不支持解析 {suffix or "未知"} 格式')


def blocks_from_markdown(
    markdown: str, options: ParseOptions | None = None,
) -> list[ParsedBlock]:
    """Split remote parser output into blank-line separated blocks under ``max_chars``.

    Shared by the Docling/MinerU/OCR adapters so every remote engine produces the same
    block shape and honours the same size limit.
    """
    options = options or ParseOptions()
    blocks: list[ParsedBlock] = []
    for number, part in enumerate(re.split(r'\n\s*\n', markdown), 1):
        text = part.strip()
        if text:
            blocks.append(ParsedBlock(text, {'block': number}))
    if options.max_chars > 0:
        total = 0
        trimmed: list[ParsedBlock] = []
        for block in blocks:
            if total >= options.max_chars:
                break
            remaining = options.max_chars - total
            text = block.text[:remaining]
            trimmed.append(ParsedBlock(text, block.source))
            total += len(text)
        blocks = trimmed
    return blocks


def parse_content(text: str, title: str = 'document') -> ParsedDocument:
    """Parse inline document content (documents stored as text rather than a file)."""
    blocks = _text_blocks(text)
    if not any(block.text.strip() for block in blocks):
        raise PlatformError('DOC_NO_TEXT', '文档不包含可索引的文本')
    return ParsedDocument(title=title, blocks=blocks, parser_name='builtin-text')


def parse_document(path: Path, options: ParseOptions | None = None) -> ParsedDocument:
    options = options or ParseOptions()
    if not path.is_file():
        raise PlatformError('DOC_PARSE_FAILED', '文档文件不存在')
    try:
        parser_name, blocks = _parse(path)
    except PlatformError:
        raise
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        raise PlatformError('DOC_PARSE_FAILED', '文档解析失败') from exc
    except Exception as exc:  # pypdf raises its own hierarchy; never leak it as a 500
        raise PlatformError('DOC_PARSE_FAILED', '文档解析失败') from exc

    if options.max_chars > 0:
        total = 0
        trimmed: list[ParsedBlock] = []
        for block in blocks:
            if total >= options.max_chars:
                break
            remaining = options.max_chars - total
            text = block.text[:remaining]
            trimmed.append(ParsedBlock(text, block.source))
            total += len(text)
        blocks = trimmed

    if not any(block.text.strip() for block in blocks):
        raise PlatformError('DOC_NO_TEXT', '文档不包含可索引的文本')
    return ParsedDocument(title=path.stem, blocks=blocks, parser_name=parser_name)
