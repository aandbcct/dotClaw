"""用内存中的合成文件验证解析范围和拒绝路径。"""

import logging
import socket
import sys
from importlib.util import find_spec
from io import BytesIO
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from dotclaw.media.extract import extract


def test_missing_gui_dependencies_only_block_affected_formats(monkeypatch):
    for package in ("PIL", "pypdfium2", "defusedxml"):
        monkeypatch.setitem(sys.modules, package, None)
    assert extract("a.txt", b"text").text == "[第1行] text"
    assert extract("a.csv", b"a,b").text.endswith("[第1行第2列] b")
    for name, data in (("a.png", b"png"), ("a.pdf", b"%PDF-"), ("a.xlsx", b"PK\x03\x04")):
        with pytest.raises(ValueError, match="更新 gui 可选依赖"):
            extract(name, data)


def test_pdf_text_does_not_require_pillow(monkeypatch):
    monkeypatch.setattr("dotclaw.media.extract.find_spec", lambda name: None if name == "PIL" else find_spec(name))
    assert "hello" in extract("a.pdf", _pdf(), 1).text
    with pytest.raises(ValueError, match="Pillow"):
        extract("a.pdf", _pdf(), 2)


@pytest.mark.parametrize("suffix", ["txt", "py", "md", "json"])
def test_text_preserves_location_and_limits_output(suffix):
    raw = ("\ufeff题目\r\n\r\n" + "甲" * 13000 + "尾部").encode()
    result = extract(f"test.{suffix}", raw)
    assert result.text.startswith("[第1行] 题目\n[第3行] ")
    assert len(result.text) == 12000 and "尾部" not in result.text
    assert "第3行" in result.notice and "截断" in result.notice
    assert result.image is None


def test_csv_quoted_fields_and_inert_formulas():
    result = extract("table.csv", b'name,,value\n"one,two",,=1+1')
    assert "[第2行第1列] one,two" in result.text
    assert "[第2行第3列] =1+1" in result.text


@pytest.mark.parametrize("name,data,page", [
    ("empty.txt", b"", None),
    pytest.param("big.txt", b"x" * (5 * 1024 * 1024 + 1), None, id="oversized-file"),
    ("bad.txt", b"secret\xff", None), ("bin.py", b"\0secret", None),
    ("image.png", b"\x89PNG\r\n\x1a\nsecret", None), ("bad.jpg", b"\xff\xd8\xffsecret", None),
    ("bad.pdf", b"%PDF-1.4\nsecret", None), ("bad.xlsx", b"PK\x03\x04secret", None),
    ("bad.csv", b'"secret', None), ("x.exe", b"secret", None),
    ("bad.docm", b"secret", None), ("x.txt", b"secret", 1),
    ("x.pdf", b"secret", 0), ("x.pdf", b"secret", True),
])
def test_invalid_input_has_safe_error(name, data, page):
    with pytest.raises(ValueError) as error:
        extract(name, data, page)
    assert "secret" not in str(error.value)
    assert any("\u4e00" <= ch <= "\u9fff" for ch in str(error.value))


@pytest.mark.parametrize("fmt", ["PNG", "JPEG"])
def test_decode_reencode_and_strip_metadata(fmt, caplog):
    from PIL import Image, PngImagePlugin

    stream = BytesIO()
    source = Image.new("RGB", (32, 24), "red")
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "secret")
    exif = Image.Exif()
    exif[270] = "secret"
    exif[274] = 6
    source.save(stream, fmt, pnginfo=metadata, exif=exif)
    raw = stream.getvalue()
    assert b"secret" in raw
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        result = extract(f"test.{fmt}", raw)
        with pytest.raises(ValueError):
            extract(f"test.{fmt}", raw[:-20])
        logging.getLogger("PIL.TiffImagePlugin").debug("解析完成")
    assert "secret" not in caplog.text and "解析完成" in caplog.text
    assert result.media_type == f"image/{fmt.lower()}"
    assert b"secret" not in result.image
    with Image.open(BytesIO(result.image)) as pixels:
        pixels.load()
        assert pixels.size == (24, 32)
        assert not pixels.getexif()
    with pytest.raises(ValueError):
        extract("wrong.jpg" if fmt == "PNG" else "wrong.png", raw)


def test_pixel_limit_before_load():
    from PIL import Image

    stream = BytesIO()
    Image.new("1", (4000, 3001)).save(stream, "PNG")
    with pytest.raises(ValueError, match="像素"):
        extract("large.png", stream.getvalue())


def _package(files):
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", '<Types><Default ContentType="application/xml"/></Types>')
        for path, value in files.items():
            package.writestr(path, value)
    return output.getvalue()


_WORD = """<w:document xmlns:w="urn:word"><w:body>
<w:p><w:r><w:t>第一</w:t></w:r><w:r><w:t>段</w:t></w:r></w:p>
<w:tbl><w:tr><w:tc><w:p><w:r><w:t>表格</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
</w:body></w:document>"""


def test_docx_preserves_order_including_table_paragraphs():
    result = extract("a.docx", _package({"word/document.xml": _WORD}))
    assert result.text == "[正文第1段] 第一段\n[正文第2段] 表格"


@pytest.mark.parametrize("path,content", [
    ("word/vbaProject.bin", b"macro"),
    pytest.param("word/media/big.png", b"x" * (24 * 1024 * 1024), id="oversized-package"),
    ("_rels/.rels", '<!DOCTYPE a [<!ENTITY x "secret">]><a>&x;</a>'),
])
def test_reject_unsafe_package(path, content):
    with pytest.raises(ValueError):
        extract("a.docx", _package({"word/document.xml": _WORD, path: content}))


def test_sparse_xlsx_uses_real_coordinates_and_only_cached_values():
    raw = _package({
        "xl/workbook.xml": '<workbook xmlns:r="urn:r"><sheets><sheet name="预算" r:id="x"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": (
            '<Relationships><Relationship Id="x" Target="/xl/worksheets/sheet2.xml" '
            'Type="urn:r/worksheet"/></Relationships>'),
        "xl/sharedStrings.xml": "<sst><si><t>金额</t></si></sst>",
        "xl/worksheets/sheet2.xml": """<worksheet><sheetData><row r="9">
        <c r="B9" t="s"><v>0</v></c><c r="C9" t="inlineStr"><is><t>元</t></is></c>
        <c r="D9"><f>1+1</f><v>2</v></c><c r="E9"><f>SECRET()</f></c>
        </row></sheetData></worksheet>""",
    })
    result = extract("a.xlsx", raw)
    assert result.text == "[预算!B9] 金额\n[预算!C9] 元\n[预算!D9] 2"
    assert "不计算" in result.notice


def _pdf(link=False):
    # 第一页含文字，第二页只有内嵌位图，模拟没有文字层的扫描件。
    streams = [b"BT /F1 14 Tf 10 50 Td (hello) Tj ET",
               b"q 80 0 0 80 10 10 cm BI /W 2 /H 2 /BPC 8 /CS /G ID \x00\xff\xff\x00 EI Q"]
    annotation = (b"/Annots [<< /Type /Annot /Subtype /Link /Rect [0 0 50 50] "
                  b"/A << /S /URI /URI (https://example.invalid) >> >>]") if link else b""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Contents 6 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> " + annotation + b" >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        *(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(s), s) for s in streams),
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n%s\nendobj\n" % (i, obj))
    start = len(data)
    data.extend(b"xref\n0 8\n0000000000 65535 f \n")
    for offset in offsets:
        data.extend(b"%010d 00000 n \n" % offset)
    data.extend(b"trailer\n<< /Size 8 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start)
    return bytes(data)


def test_pdf_text_and_explicit_scan_page():
    data = _pdf()
    result = extract("test.pdf", data)
    assert "[第1页] hello" in result.text and "第2页无文字" in result.notice
    scan = extract("test.pdf", data, 2)
    assert scan.image.startswith(b"\x89PNG") and "第2页图像" in scan.notice
    with pytest.raises(ValueError, match="页码"):
        extract("test.pdf", data, 3)


def test_pdf_scan_checks_embedded_pixels_before_render(monkeypatch):
    monkeypatch.setattr("dotclaw.media.extract._MAX_PIXELS", 3)
    with pytest.raises(ValueError, match="内嵌图片像素超限"):
        extract("test.pdf", _pdf(), 2)


def test_links_keep_visible_text_without_resolving_targets(monkeypatch):
    network = Mock(side_effect=AssertionError("解析附件不得访问网络"))
    monkeypatch.setattr(socket, "getaddrinfo", network)
    monkeypatch.setattr(socket.socket, "connect", network)
    word = """<w:document xmlns:w="urn:word" xmlns:r="urn:r"><w:body>
    <w:p><w:hyperlink r:id="x"><w:r><w:t>项目主页</w:t></w:r></w:hyperlink></w:p>
    </w:body></w:document>"""
    rels = """<Relationships><Relationship Id="x" TargetMode="External"
    Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
    Target="https://example.invalid"/></Relationships>"""
    files = {"word/document.xml": word, "word/_rels/document.xml.rels": rels}
    assert extract("a.docx", _package(files)).text == "[正文第1段] 项目主页"
    assert extract("test.pdf", _pdf(link=True)).text.strip() == "[第1页] hello"
    files["word/_rels/document.xml.rels"] = rels.replace("/hyperlink", "/image")
    with pytest.raises(ValueError, match="外部资源"):
        extract("a.docx", _package(files))
    network.assert_not_called()
