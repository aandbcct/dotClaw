"""只在内存里读取附件。解析结果标出实际送给模型的范围。"""

from __future__ import annotations

import csv
import logging
import math
import posixpath
import re
import struct
import threading
import zlib
from collections.abc import Iterable, Iterator
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from importlib.util import find_spec
from io import BytesIO, StringIO
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element, ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

if TYPE_CHECKING:
    from PIL import Image

_MAX_BYTES = 5 * 1024 * 1024
_MAX_PIXELS = 12_000_000
_MAX_TEXT = 12_000
_MAX_PAGES = 50
_MAX_EXPANDED = 24 * 1024 * 1024
_PDF_LOCK = threading.Lock()
_READING_IMAGE = ContextVar("dotclaw_reading_image", default=False)
_IMAGES = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG"}
_TEXT = frozenset(
    "txt md markdown log json jsonl yaml yml toml ini xml html css sql py js jsx ts tsx "
    "java c h cpp hpp cs go rs rb php sh ps1 vue kotlin kt swift scss less lua r tsv".split()
)
FILE_EXTENSIONS = tuple(f".{suffix}" for suffix in sorted({*_IMAGES, *_TEXT, "csv", "pdf", "docx", "xlsx"}))

# Pillow 可在调试日志中输出 EXIF 原值和 PNG 色彩配置名称，只过滤当前附件解析期间的记录。
for _logger in ("PIL.TiffImagePlugin", "PIL.PngImagePlugin"):
    logging.getLogger(_logger).addFilter(lambda record: record.levelno > logging.DEBUG or not _READING_IMAGE.get())


@dataclass(frozen=True)
class Extracted:
    """供只读问答使用的文字或规范化图像及范围说明。"""

    text: str
    image: bytes | None
    media_type: str
    notice: str


class _Rejected(ValueError):
    """可以直接展示给用户的解析限制。"""


def _collect(parts: Iterable[tuple[str, str]], scope: str) -> Extracted:
    output = StringIO()
    first = last = ""
    truncated = False
    for location, value in parts:
        if not value.strip():
            continue
        prefix = ("\n" if first else "") + f"[{location}] "
        remaining = _MAX_TEXT - output.tell() - len(prefix)
        if remaining <= 0:
            truncated = True
            break
        first = first or location
        last = location
        output.write(prefix)
        output.write(value[:remaining])
        if len(value) > remaining:
            truncated = True
            break
    if not first:
        raise _Rejected("未提取到可读文字，请检查文件内容。")
    notice = f"{scope}，读取范围从{first}到{last}。"
    if truncated:
        notice += f"已截断，仅提供前 {_MAX_TEXT} 字符以内的内容，末项可能不完整。"
    return Extracted(output.getvalue(), None, "text/plain", notice)


def _text(raw: bytes, suffix: str) -> Extracted:
    value = raw.decode("utf-8-sig")
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", value):
        raise _Rejected("请上传 UTF-8 纯文本文件。")
    lines = StringIO(value, newline=None)
    if suffix == "csv":
        rows = csv.reader(lines, strict=True)
        return _collect(
            ((f"第{i}行第{j}列", cell) for i, row in enumerate(rows, 1)
             for j, cell in enumerate(row, 1)),
            "CSV（按记录计行）",
        )
    return _collect(((f"第{i}行", line.rstrip("\n")) for i, line in enumerate(lines, 1)), "UTF-8 文本")


def _encode(image: Image.Image, fmt: str, notice: str) -> Extracted:
    image.info.clear()
    output = BytesIO()
    image.save(output, format=fmt)
    if output.tell() > _MAX_BYTES:
        raise _Rejected("重新编码后的图片超过 5 MiB，请缩小图片。")
    return Extracted("", output.getvalue(), f"image/{fmt.lower()}", notice)


def _image(raw: bytes, fmt: str) -> Extracted:
    from PIL import Image, ImageOps

    with Image.open(BytesIO(raw), formats=[fmt]) as source:
        if source.width * source.height > _MAX_PIXELS or max(source.size) > 16_384:
            raise _Rejected("图片尺寸过大，请缩小到 1200 万像素以内且单边不超过 16384。")
        if getattr(source, "is_animated", False):
            raise _Rejected("仅支持静态图片。")
        source.verify()
    # 校验文件结构后重新打开，强制完整解码并应用方向，再丢弃原始元数据。
    with Image.open(BytesIO(raw), formats=[fmt]) as source:
        source.load()
        pixels = ImageOps.exif_transpose(source).convert("RGBA" if fmt == "PNG" else "RGB")
        return _encode(pixels, fmt, f"完整图片 {pixels.width} × {pixels.height}，已移除元数据。")


def _pdf(raw: bytes, page: int | None) -> Extracted:
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdf_raw

    # PDFium 不支持并发调用。不开启表单环境，不执行动作，也不解析外部资源。
    with _PDF_LOCK, closing(pdfium.PdfDocument(raw)) as document:
        count = len(document)
        if not count or (page is not None and page > count):
            raise _Rejected("PDF 页码超出范围。")
        parts = []
        scans = []
        start = page or 1
        stop = page or min(count, _MAX_PAGES)
        size = 0
        for number in range(start, stop + 1):
            sheet = document[number - 1]
            try:
                with closing(sheet.get_textpage()) as layer:
                    length = layer.count_chars()
                    if length > 200_000:
                        raise _Rejected("PDF 单页文字过多，请拆分文件。")
                    value = layer.get_text_bounded() if length else ""
                if value.strip():
                    parts.append((f"第{number}页", value))
                    size += len(value)
                    if size > _MAX_TEXT:
                        break
                elif page is not None or count == 1:
                    if find_spec("PIL") is None:
                        raise _Rejected("读取扫描页需要 Pillow，请更新 gui 可选依赖。")
                    width, height = sheet.get_size()
                    if not all(math.isfinite(v) and 1 <= v <= 8192 for v in (width, height)):
                        raise _Rejected("PDF 页面尺寸超限。")
                    pixels = 0
                    for image in sheet.get_objects(filter=[pdf_raw.FPDF_PAGEOBJ_IMAGE]):
                        w, h = image.get_px_size()
                        pixels += w * h
                        if pixels > _MAX_PIXELS or max(w, h) > 16_384:
                            raise _Rejected("PDF 页面内嵌图片像素超限，请压缩后重试。")
                    with closing(sheet.render(scale=min(2, 2500 / max(width, height)))) as bitmap:
                        return _encode(bitmap.to_pil().convert("RGB"), "PNG",
                                       f"PDF 共 {count} 页，仅读取第{number}页图像。")
                else:
                    scans.append(str(number))
            finally:
                sheet.close()
        if not parts:
            raise _Rejected(f"PDF 前 {stop} 页未检测到文字，请指定页码读取扫描图像。")
        scope = f"PDF 共 {count} 页"
        if page is None and count > stop:
            scope += f"，已截断至前 {stop} 页"
        if scans:
            scope += f"，第{'、'.join(scans)}页无文字，已跳过，可指定页码读图"
        return _collect(parts, scope)


def _xml(archive: ZipFile, path: str) -> Element:
    from defusedxml import ElementTree

    # 禁止 DTD 和实体，同时限制树规模，避免大量短标签放大内存占用。
    with archive.open(path) as stream:
        parser = ElementTree.iterparse(stream, events=("start", "end"), forbid_dtd=True)
        depth = nodes = 0
        for event, _ in parser:
            if event == "start":
                depth += 1
                nodes += 1
                if nodes > 150_000 or depth > 64:
                    raise _Rejected("文档结构过于复杂，请拆分文件。")
            else:
                depth -= 1
        return parser.root


def _paragraphs(root: Element) -> Iterator[tuple[str, str]]:
    body = root.find("{*}body")
    if body is None:
        raise _Rejected("DOCX 缺少正文。")
    for i, paragraph in enumerate(body.iterfind(".//{*}p"), 1):
        text = []
        for node in paragraph.iter():
            tag = node.tag.rsplit("}", 1)[-1]
            if tag == "t":
                text.append(node.text or "")
            elif tag in ("tab", "br", "cr"):
                text.append("\t" if tag == "tab" else "\n")
        yield f"正文第{i}段", "".join(text)


def _cells(archive: ZipFile) -> Iterator[tuple[str, str]]:
    workbook = _xml(archive, "xl/workbook.xml")
    rels = _xml(archive, "xl/_rels/workbook.xml.rels")
    targets = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels
               if rel.attrib["Type"].endswith("/worksheet")}
    strings = []
    if "xl/sharedStrings.xml" in archive.namelist():
        strings = ["".join(t.text or "" for t in entry.iterfind(".//{*}t"))
                   for entry in _xml(archive, "xl/sharedStrings.xml").findall("{*}si")]
    sheets = workbook.findall("{*}sheets/{*}sheet")
    if len(sheets) > 50:
        raise _Rejected("工作表超过 50 张，请拆分文件。")
    seen = set()
    for sheet in sheets:
        name = sheet.attrib["name"]
        rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), "")
        path = posixpath.normpath(posixpath.join("xl", targets[rid])).lstrip("/")
        if not path.startswith("xl/worksheets/") or path in seen or len(name) > 31:
            raise _Rejected("工作表位置或名称无效。")
        seen.add(path)
        # 只遍历实际存在的单元格，不按声明的最大行列分配空间。
        for cell in _xml(archive, path).iterfind("{*}sheetData/{*}row/{*}c"):
            ref = cell.attrib["r"]
            if not re.fullmatch(r"[A-Z]{1,3}[1-9]\d{0,6}", ref):
                raise _Rejected("工作表单元格位置无效。")
            kind = cell.get("t")
            value = cell.findtext("{*}v", "")
            if kind == "s":
                if not value.isdecimal():
                    raise _Rejected("工作表共享文本索引无效。")
                value = strings[int(value)]
            elif kind == "inlineStr":
                value = "".join(t.text or "" for t in cell.iterfind("{*}is//{*}t"))
            elif kind == "b":
                value = {"1": "TRUE", "0": "FALSE"}[value]
            yield f"{name}!{ref}", value


def _office(raw: bytes, suffix: str) -> Extracted:
    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        if (len(entries) > 512 or sum(entry.file_size for entry in entries) > _MAX_EXPANDED
                or len(set(archive.namelist())) != len(entries)):
            raise _Rejected("文档展开超限或存在重复条目，请拆分文件。")
        for entry in entries:
            path = entry.filename.lower()
            if (entry.flag_bits & 1 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                    or path.endswith(".bin") or "/externallinks/" in path
                    or "/embeddings/" in path or "/activex/" in path):
                raise _Rejected("不支持加密、宏、嵌入对象或外部引用。")
            if path.endswith(".rels"):
                for rel in _xml(archive, entry.filename):
                    # 只读取正文中的超链接显示文字，不解析关系中的目标地址。
                    if rel.get("Type") in {
                        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                        "http://purl.oclc.org/ooxml/officeDocument/relationships/hyperlink",
                    }:
                        continue
                    target = rel.attrib["Target"].strip()
                    if (rel.get("TargetMode", "Internal") != "Internal"
                            or re.match(r"^[a-zA-Z][\w+.-]*:|^//", target) or "\\" in target):
                        raise _Rejected("请移除文档引用的外部资源。")
        types = _xml(archive, "[Content_Types].xml")
        if any("macroenabled" in item.attrib["ContentType"].lower() for item in types):
            raise _Rejected("不支持含宏的文档。")
        if suffix == "docx":
            return _collect(_paragraphs(_xml(archive, "word/document.xml")), "DOCX 仅正文段落，含表格内文字")
        return _collect(_cells(archive), "XLSX 仅读取原始值，公式只取已有缓存，不计算")


def extract(name: str, raw: bytes, page: int | None = None) -> Extracted:
    """文件名仅用于判断格式，不作为本地路径。"""
    if not raw or len(raw) > _MAX_BYTES:
        raise _Rejected("文件不能为空或超过 5 MiB。")
    suffix = name.rpartition(".")[2].lower() if "." in name else ""
    if page is not None and (suffix != "pdf" or type(page) is not int or page < 1):
        raise _Rejected("仅 PDF 可指定页码，页码从 1 开始。")
    # 只在对应格式缺包时提示更新。已安装的库自身导入失败应原样暴露。
    format_errors: tuple[type[Exception], ...] = ()
    if suffix in _IMAGES:
        if find_spec("PIL") is None:
            raise _Rejected("读取图片需要 Pillow，请更新 gui 可选依赖。")
        from PIL import Image

        format_errors = (Image.DecompressionBombError,)
    elif suffix == "pdf":
        if find_spec("pypdfium2") is None:
            raise _Rejected("读取 PDF 需要 pypdfium2，请更新 gui 可选依赖。")
        from pypdfium2 import PdfiumError

        format_errors = (PdfiumError,)
    elif suffix in ("docx", "xlsx"):
        if find_spec("defusedxml") is None:
            raise _Rejected("读取 Office 文档需要 defusedxml，请更新 gui 可选依赖。")
        from defusedxml.common import DefusedXmlException

        format_errors = (DefusedXmlException,)
    try:
        if suffix in _IMAGES:
            token = _READING_IMAGE.set(True)
            try:
                return _image(raw, _IMAGES[suffix])
            finally:
                _READING_IMAGE.reset(token)
        if suffix in _TEXT or suffix == "csv":
            return _text(raw, suffix)
        if suffix == "pdf" and raw.startswith(b"%PDF-"):
            return _pdf(raw, page)
        if suffix in ("docx", "xlsx") and raw.startswith(b"PK\x03\x04"):
            return _office(raw, suffix)
    except _Rejected:
        raise
    except (OSError, ValueError, SyntaxError, LookupError, OverflowError, EOFError, NotImplementedError,
            BadZipFile, zlib.error, struct.error, csv.Error, ParseError, *format_errors):
        raise ValueError("文件损坏、编码错误或格式不受支持，请检查后重试。") from None
    raise _Rejected("文件格式不支持或与扩展名不符。")
