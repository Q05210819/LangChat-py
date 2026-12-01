"""Built-in document parsing: real files, real parsers, no mocks.

Samples are generated as minimal but valid containers (PDF, OOXML zips) so the parsers
are exercised against actual bytes. Corrupt and text-less inputs must fail loudly instead
of producing an empty "indexed" document.
"""

import zipfile
from pathlib import Path

import pytest

from app.api.errors import PlatformError
from app.knowledge.parsers import ParseOptions, parse_document
from app.knowledge.segments import chunk_document


def zip_bytes(members: dict[str, str]) -> bytes:
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, text in members.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def make_pdf(text: str | None) -> bytes:
    content = b'' if text is None else f'BT /F1 24 Tf 72 720 Td ({text}) Tj ET'.encode()
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R '
        b'/Resources << /Font << /F1 5 0 R >> >> >>',
        b'<< /Length %d >>\nstream\n' % len(content) + content + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    out = bytearray(b'%PDF-1.4\n')
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f'{number} 0 obj\n'.encode() + body + b'\nendobj\n'
    xref = len(out)
    out += f'xref\n0 {len(objects) + 1}\n'.encode()
    out += b'0000000000 65535 f \n'
    for offset in offsets:
        out += f'{offset:010d} 00000 n \n'.encode()
    out += (
        f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n'
        f'startxref\n{xref}\n%%EOF\n'
    ).encode()
    return bytes(out)


def make_docx(paragraphs: list[str]) -> bytes:
    body = ''.join(
        f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>' for text in paragraphs
    )
    return zip_bytes({
        '[Content_Types].xml': (
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/'
            'package/2006/content-types"><Default Extension="xml" ContentType="'
            'application/xml"/></Types>'
        ),
        'word/document.xml': (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/'
            f'2006/main"><w:body>{body}</w:body></w:document>'
        ),
    })


def make_xlsx(rows: list[list[str]]) -> bytes:
    strings: list[str] = []
    sheet_rows = []
    for row_index, row in enumerate(rows, 1):
        cells = []
        for column_index, value in enumerate(row):
            strings.append(value)
            ref = f'{chr(ord("A") + column_index)}{row_index}'
            cells.append(f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>')
        sheet_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    shared = ''.join(f'<si><t>{value}</t></si>' for value in strings)
    return zip_bytes({
        'xl/workbook.xml': (
            '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships"><sheets>'
            '<sheet name="数据" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        'xl/_rels/workbook.xml.rels': (
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.'
            'org/package/2006/relationships"><Relationship Id="rId1" Type="http://'
            'schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>'
        ),
        'xl/sharedStrings.xml': (
            '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/'
            f'spreadsheetml/2006/main">{shared}</sst>'
        ),
        'xl/worksheets/sheet1.xml': (
            '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/'
            f'spreadsheetml/2006/main"><sheetData>{"".join(sheet_rows)}</sheetData>'
            '</worksheet>'
        ),
    })


def make_pptx(slides: list[list[str]]) -> bytes:
    members = {}
    for index, paragraphs in enumerate(slides, 1):
        body = ''.join(
            f'<a:p><a:r><a:t>{text}</a:t></a:r></a:p>' for text in paragraphs
        )
        members[f'ppt/slides/slide{index}.xml'] = (
            '<?xml version="1.0"?><p:sld xmlns:a="http://schemas.openxmlformats.org/'
            'drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/'
            f'presentationml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody>{body}'
            '</p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
        )
    return zip_bytes(members)


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def test_text_markdown_csv_are_parsed_with_source_locations(tmp_path):
    text = parse_document(
        write(tmp_path, 'a.txt', '第一段\n\n第二段'.encode()), ParseOptions(),
    )
    assert text.parser_name == 'builtin-text'
    assert [block.text for block in text.blocks] == ['第一段', '第二段']
    assert text.blocks[1].source == {'line': 3}

    markdown = parse_document(
        write(tmp_path, 'a.md', '# 标题\n\n正文内容\n\n## 小节\n\n更多'.encode()),
        ParseOptions(),
    )
    assert markdown.parser_name == 'builtin-markdown'
    assert markdown.blocks[0].text == '# 标题'

    csv_doc = parse_document(
        write(tmp_path, 'a.csv', '姓名,城市\nAlice,北京\nBob,上海\n'.encode()),
        ParseOptions(),
    )
    assert csv_doc.blocks[0].text == '姓名\t城市'
    assert csv_doc.blocks[2].source == {'row': 3}


def test_pdf_docx_xlsx_pptx_extract_real_text(tmp_path):
    pdf = parse_document(write(tmp_path, 'a.pdf', make_pdf('Hello PDF')), ParseOptions())
    assert pdf.parser_name == 'builtin-pdf'
    assert 'Hello PDF' in ''.join(block.text for block in pdf.blocks)
    assert pdf.blocks[0].source == {'page': 1}

    docx = parse_document(
        write(tmp_path, 'a.docx', make_docx(['合同标题', '第一条款'])), ParseOptions(),
    )
    assert docx.parser_name == 'builtin-docx'
    assert [block.text for block in docx.blocks] == ['合同标题', '第一条款']

    xlsx = parse_document(
        write(tmp_path, 'a.xlsx', make_xlsx([['姓名', '城市'], ['Alice', '北京']])),
        ParseOptions(),
    )
    assert xlsx.parser_name == 'builtin-xlsx'
    assert xlsx.blocks[1].text == 'Alice\t北京'
    assert xlsx.blocks[1].source == {'sheet': '数据', 'row': 2}

    pptx = parse_document(
        write(tmp_path, 'a.pptx', make_pptx([['第一页标题', '要点一'], ['第二页']])),
        ParseOptions(),
    )
    assert pptx.parser_name == 'builtin-pptx'
    assert [block.text for block in pptx.blocks] == ['第一页标题', '要点一', '第二页']
    assert pptx.blocks[2].source == {'slide': 2}


def test_text_chunking_respects_size_and_overlap():
    path_text = '。'.join(['第一句内容'] * 200)
    parsed = parse_document(
        _write_text(path_text), ParseOptions(chunk_size=100, overlap=20),
    )
    segments = chunk_document(parsed, strategy='TEXT', chunk_size=100, overlap=20)
    assert len(segments) > 1
    assert all(segment.content_revision == 1 for segment in segments)
    assert all(len(segment.text) <= 100 for segment in segments)
    # Overlap: the next segment starts inside the previous one.
    assert segments[1].text[:10] in segments[0].text


def test_markdown_and_qa_chunking_split_on_structure(tmp_path):
    markdown = parse_document(
        write(
            tmp_path, 'a.md',
            '# 一\n\n内容一\n\n## 二\n\n内容二\n\n### 三\n\n内容三'.encode(),
        ),
        ParseOptions(),
    )
    sections = chunk_document(markdown, strategy='MARKDOWN', chunk_size=200, overlap=0)
    assert [segment.text.splitlines()[0] for segment in sections] == ['# 一', '## 二', '### 三']

    qa = parse_document(
        write(
            tmp_path, 'qa.txt',
            'Q: 问题一\nA: 回答一\n\nQ: 问题二\nA: 回答二'.encode(),
        ),
        ParseOptions(),
    )
    pairs = chunk_document(qa, strategy='QA', chunk_size=200, overlap=0)
    assert len(pairs) == 2
    assert pairs[0].text.startswith('Q: 问题一')
    assert pairs[1].source.get('qa') is True


def test_corrupt_and_unsupported_files_fail_with_specific_codes(tmp_path):
    with pytest.raises(PlatformError) as corrupt:
        parse_document(write(tmp_path, 'bad.docx', b'not a zip'), ParseOptions())
    assert corrupt.value.code == 'DOC_PARSE_FAILED'

    with pytest.raises(PlatformError) as unsupported:
        parse_document(write(tmp_path, 'a.exe', b'MZ'), ParseOptions())
    assert unsupported.value.code == 'DOC_PARSE_UNSUPPORTED'

    with pytest.raises(PlatformError) as empty:
        parse_document(write(tmp_path, 'empty.txt', b'   \n\n  '), ParseOptions())
    assert empty.value.code == 'DOC_NO_TEXT'


def test_scanned_pdf_without_text_is_reported_not_indexed(tmp_path):
    with pytest.raises(PlatformError) as scanned:
        parse_document(write(tmp_path, 'scan.pdf', make_pdf(None)), ParseOptions())
    assert scanned.value.code == 'DOC_NO_TEXT'


def _write_text(text: str) -> Path:
    import tempfile

    handle = tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False, encoding='utf-8')
    handle.write(text)
    handle.close()
    return Path(handle.name)
