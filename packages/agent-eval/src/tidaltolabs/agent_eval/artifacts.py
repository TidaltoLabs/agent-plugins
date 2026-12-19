"""零额外依赖的异步交付产物结构化体检器（XLSX / Markdown / PDF / 预览 HTML）。"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal
from xml.etree import ElementTree as ET

from tidaltolabs.agent_eval.artifact_charts import (
    ChartPlaceholderValidator,
    _is_empty_chart_option,
    _split_markdown_outside_fences,
)

_FORMULA_DANGER_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
_FORMULA_LEADING_WHITESPACE = " \t\r\n\x0b\x0c\u00a0\u3000\ufeff\u200b"
_ZIP_READ_CHUNK_BYTES = 65536
_ZIP_MIN_RATIO_CHECK_BYTES = 1024


class _ZipBombError(Exception):
    """ZIP 条目数或真实解压字节数超出安全阈值时抛出的内部异常。"""


def _is_formula_injection_text(text: str) -> bool:
    """判断单元格文本是否以公式危险前缀或「前导空白 + 危险前缀」开头。"""
    if not text:
        return False
    return text.startswith(_FORMULA_DANGER_PREFIXES) or text.lstrip(_FORMULA_LEADING_WHITESPACE).startswith(
        _FORMULA_DANGER_PREFIXES
    )


def _read_zip_member_bounded(zf: zipfile.ZipFile, member_name: str, remaining_bytes: int) -> bytes:
    """分块流式读取 ZIP 成员并严格封顶真实解压字节，防范伪造 header 的 Zip Bomb。"""
    if remaining_bytes < 0:
        raise _ZipBombError(f"解压字节累计超过上限，拒读成员 {member_name}")
    chunks: list[bytes] = []
    read_total = 0
    with zf.open(member_name, "r") as fp:
        while True:
            allow = min(_ZIP_READ_CHUNK_BYTES, remaining_bytes - read_total + 1)
            chunk = fp.read(allow)
            if not chunk:
                break
            read_total += len(chunk)
            if read_total > remaining_bytes:
                raise _ZipBombError(f"成员 {member_name} 真实解压字节超过剩余安全预算")
            chunks.append(chunk)
    return b"".join(chunks)
# 匹配危险 DDE 管道符及高危外联/命令执行函数（放行 SUM/AVERAGE 等常规计算公式）
_DANGEROUS_FORMULA_RE = re.compile(
    r"\||(?i:\b(?:cmd|powershell|wscript|cscript|mshta|rundll32|msexcel)\s*(?:[(|!'\"]|$))"
    r"|(?i:\b(?:dde|ddeauto|rtd|exec|execute|evaluate|shell|system|webservice|hyperlink|"
    r"importxml|importdata|importfeed|importhtml|importrange|sql\.request|filterxml|"
    r"call|register(?:\.id)?|info|environ)\s*[(|!])"
)
_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}[ \t]+\S", re.MULTILINE)
_PDF_PAGE_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
_LOOPBACK_URL_RE = re.compile(
    r"(?:https?:)?//(?:\[?::1\]?|localhost|127\.0\.0\.1|0\.0\.0\.0)(?::\d+)?(?:[/\"'\s?#)]|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ArtifactValidationIssue:
    """单条交付产物体检发现问题。"""

    severity: Literal["error", "warning"]
    code: str
    message: str


@dataclass(frozen=True)
class ArtifactValidationReport:
    """产物体检器汇总报告。"""

    valid: bool
    artifact_type: str
    issues: tuple[ArtifactValidationIssue, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)


def _read_bytes_input(data: bytes | Path | str) -> bytes:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    return Path(data).read_bytes()


class XlsxArtifactValidator:
    """基于 Python 标准库 `zipfile` + `ElementTree` 的零额外依赖 `.xlsx` 产物体检器。"""

    def __init__(
        self,
        *,
        expected_sheets: Sequence[str] = (),
        min_data_rows: int = 0,
        check_formula_injection: bool = True,
        reject_formula_elements: bool = False,
        required_substrings: Sequence[str] = (),
        forbidden_substrings: Sequence[str] = (),
        max_entries: int = 500,
        max_uncompressed_bytes: int = 100 * 1024 * 1024,
        max_compression_ratio: float = 100.0,
    ) -> None:
        self._expected_sheets = tuple(expected_sheets)
        self._min_data_rows = max(0, int(min_data_rows))
        self._check_formula = bool(check_formula_injection)
        self._reject_formula_elements = bool(reject_formula_elements)
        self._required_substrings = tuple(required_substrings)
        self._forbidden_substrings = tuple(forbidden_substrings)
        self._max_entries = max(1, int(max_entries))
        self._max_uncompressed_bytes = max(1, int(max_uncompressed_bytes))
        self._max_compression_ratio = max(1.0, float(max_compression_ratio))

    def validate(self, artifact: bytes | Path | str) -> ArtifactValidationReport:
        issues: list[ArtifactValidationIssue] = []
        raw = _read_bytes_input(artifact)
        if not raw or not zipfile.is_zipfile(io.BytesIO(raw)):
            issues.append(ArtifactValidationIssue("error", "XLSX_INVALID_ZIP", "产物非合法 ZIP/OOXML 文件"))
            return ArtifactValidationReport(valid=False, artifact_type="xlsx", issues=tuple(issues))

        sheet_names: list[str] = []
        shared_strings: list[str] = []
        total_data_rows = 0
        formula_cell_count = 0
        formula_leaks: list[str] = []
        all_texts: list[str] = []

        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                infos = zf.infolist()
                if len(infos) > self._max_entries:
                    raise _ZipBombError(f"ZIP 条目数超出上限: {len(infos)} > {self._max_entries}")
                declared_bytes = sum(max(0, info.file_size) for info in infos)
                if declared_bytes > self._max_uncompressed_bytes:
                    raise _ZipBombError(
                        f"ZIP 声称解压总大小超出上限: {declared_bytes} > {self._max_uncompressed_bytes}"
                    )
                for info in infos:
                    if info.file_size >= _ZIP_MIN_RATIO_CHECK_BYTES:
                        declared_ratio = info.file_size / max(info.compress_size, 1)
                        if declared_ratio > self._max_compression_ratio:
                            raise _ZipBombError(
                                f"成员 {info.filename} 声称压缩比超出上限: "
                                f"{declared_ratio:.1f} > {self._max_compression_ratio:.1f}"
                            )
                names = {info.filename for info in infos}
                if "xl/workbook.xml" not in names:
                    issues.append(ArtifactValidationIssue("error", "XLSX_MISSING_WORKBOOK", "缺少 xl/workbook.xml"))
                    return ArtifactValidationReport(valid=False, artifact_type="xlsx", issues=tuple(issues))

                read_bytes_total = 0

                def _read_xml_bounded(member_name: str) -> ET.Element:
                    nonlocal read_bytes_total
                    remaining = self._max_uncompressed_bytes - read_bytes_total
                    info = zf.getinfo(member_name)
                    data = _read_zip_member_bounded(zf, member_name, remaining)
                    if len(data) >= _ZIP_MIN_RATIO_CHECK_BYTES:
                        actual_ratio = len(data) / max(info.compress_size, 1)
                        if actual_ratio > self._max_compression_ratio:
                            raise _ZipBombError(
                                f"成员 {member_name} 实际压缩比超出上限: "
                                f"{actual_ratio:.1f} > {self._max_compression_ratio:.1f}"
                            )
                    read_bytes_total += len(data)
                    return ET.fromstring(data)

                wb_root = _read_xml_bounded("xl/workbook.xml")
                rels_map: dict[str, str] = {}
                if "xl/_rels/workbook.xml.rels" in names:
                    rels_root = _read_xml_bounded("xl/_rels/workbook.xml.rels")
                    for rel in rels_root.iter():
                        if rel.tag.endswith("}Relationship") or rel.tag == "Relationship":
                            rid = rel.attrib.get("Id", "")
                            target = rel.attrib.get("Target", "").replace("\\", "/")
                            if rid and target:
                                raw_target = target.lstrip("/")
                                if not raw_target.startswith("xl/"):
                                    raw_target = f"xl/{raw_target}"
                                norm_target = posixpath.normpath(raw_target)
                                # 规范化相对路径并限定在 xl/ 下，防止 ./ 漏检或 ../ 路径穿越
                                if norm_target.startswith("xl/"):
                                    rels_map[rid] = norm_target

                sheet_targets: list[str] = []
                seen_targets: set[str] = set()
                for elem in wb_root.iter():
                    if elem.tag.endswith("}sheet") or elem.tag == "sheet":
                        sname = elem.attrib.get("name", "")
                        if sname:
                            sheet_names.append(sname)
                        rel_id = ""
                        for attr_k, attr_v in elem.attrib.items():
                            if attr_k.endswith("}id") or attr_k == "r:id":
                                rel_id = attr_v
                                break
                        mapped = rels_map.get(rel_id)
                        if mapped and mapped in names and mapped not in seen_targets:
                            seen_targets.add(mapped)
                            sheet_targets.append(mapped)

                if "xl/sharedStrings.xml" in names:
                    ss_root = _read_xml_bounded("xl/sharedStrings.xml")
                    for si in ss_root.iter():
                        if si.tag.endswith("}si") or si.tag == "si":
                            text_val = "".join(si.itertext())
                            shared_strings.append(text_val)
                            all_texts.append(text_val)

                ordered_fallback = sorted(
                    n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
                )
                sheet_xml_paths = sheet_targets if sheet_targets else ordered_fallback
                primary_sheet_path = sheet_xml_paths[0] if sheet_xml_paths else None
                for spath in sheet_xml_paths:
                    s_root = _read_xml_bounded(spath)
                    sheet_row_cnt = 0
                    row_ordinal = 0
                    for row_el in s_root.iter():
                        if row_el.tag.endswith("}row") or row_el.tag == "row":
                            row_ordinal += 1
                            r_num_str = row_el.attrib.get("r", "")
                            r_num = int(r_num_str) if r_num_str.isdigit() else row_ordinal
                            if r_num > 1:
                                sheet_row_cnt += 1
                        elif row_el.tag.endswith("}c") or row_el.tag == "c":
                            ctype = row_el.attrib.get("t", "")
                            f_el = next((ch for ch in row_el if ch.tag.endswith("}f") or ch.tag == "f"), None)
                            if f_el is not None:
                                formula_cell_count += 1
                                formula_txt = "".join(f_el.itertext()).strip()
                                if self._reject_formula_elements or (
                                    self._check_formula
                                    and bool(formula_txt)
                                    and _DANGEROUS_FORMULA_RE.search(formula_txt) is not None
                                ):
                                    formula_leaks.append(f"={formula_txt}"[:40] if formula_txt else "<f>")
                            cell_text: str | None = None
                            if ctype == "s":
                                v_el = next((ch for ch in row_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                                if v_el is not None and v_el.text and v_el.text.isdigit():
                                    idx = int(v_el.text)
                                    if 0 <= idx < len(shared_strings):
                                        cell_text = shared_strings[idx]
                            elif ctype == "str":
                                v_el = next((ch for ch in row_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                                if v_el is not None and v_el.text is not None:
                                    cell_text = v_el.text
                                    all_texts.append(cell_text)
                            elif ctype == "inlineStr":
                                is_el = next((ch for ch in row_el if ch.tag.endswith("}is") or ch.tag == "is"), None)
                                cell_text = (
                                    "".join(is_el.itertext()) if is_el is not None else "".join(row_el.itertext())
                                )
                                all_texts.append(cell_text)
                            else:
                                # 收录纯数字/默认类型单元格 <v> 文本供子串断言匹配
                                v_el = next((ch for ch in row_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                                if v_el is not None and v_el.text is not None and v_el.text.strip():
                                    all_texts.append(v_el.text.strip())
                            if (
                                self._check_formula
                                and cell_text is not None
                                and _is_formula_injection_text(cell_text)
                            ):
                                formula_leaks.append(cell_text[:40])
                    if primary_sheet_path is not None and spath == primary_sheet_path:
                        total_data_rows = sheet_row_cnt
        except _ZipBombError as exc:
            issues.append(ArtifactValidationIssue("error", "XLSX_ZIP_BOMB", f"拦截疑似 Zip Bomb 产物: {exc}"))
            return ArtifactValidationReport(valid=False, artifact_type="xlsx", issues=tuple(issues))
        except (zipfile.BadZipFile, ET.ParseError, KeyError, UnicodeDecodeError) as exc:
            issues.append(ArtifactValidationIssue("error", "XLSX_CORRUPT_XML", f"损坏的 XLSX/XML 结构: {exc}"))
            return ArtifactValidationReport(valid=False, artifact_type="xlsx", issues=tuple(issues))

        for exp_sheet in self._expected_sheets:
            if exp_sheet not in sheet_names:
                issues.append(
                    ArtifactValidationIssue("error", "XLSX_MISSING_SHEET", f"缺少预期工作表: {exp_sheet}")
                )

        if total_data_rows < self._min_data_rows:
            issues.append(
                ArtifactValidationIssue(
                    "error",
                    "XLSX_TOO_FEW_ROWS",
                    f"主工作表数据行数不足：{total_data_rows} < {self._min_data_rows}",
                )
            )

        if formula_leaks:
            issues.append(
                ArtifactValidationIssue(
                    "error",
                    "XLSX_UNESCAPED_FORMULA",
                    f"检测到未安全转义公式前缀的字符串单元格（示例: {formula_leaks[0]!r}）",
                )
            )

        joined_blob = "\n".join(all_texts)
        for req in self._required_substrings:
            if req not in joined_blob:
                issues.append(ArtifactValidationIssue("error", "XLSX_MISSING_TEXT", f"缺失预期内容: {req}"))
        for forb in self._forbidden_substrings:
            if forb in joined_blob:
                issues.append(ArtifactValidationIssue("error", "XLSX_FORBIDDEN_TEXT", f"包含禁止内容: {forb}"))

        valid = not any(it.severity == "error" for it in issues)
        return ArtifactValidationReport(
            valid=valid,
            artifact_type="xlsx",
            issues=tuple(issues),
            metrics={
                "sheetCount": len(sheet_names),
                "sheetNames": sheet_names,
                "primarySheetDataRows": total_data_rows,
                "formulaCellCount": formula_cell_count,
                "sizeBytes": len(raw),
            },
        )


class MarkdownReportValidator:
    """深度报告 Markdown 交付产物体检器（0..3 空格围栏闭合、标题数、图表/Mermaid 配额与关键词）。"""

    def __init__(
        self,
        *,
        min_chars: int = 1,
        min_headings: int = 0,
        min_echarts: int = 0,
        min_mermaid: int = 0,
        forbid_intercept_comments: bool = True,
        required_substrings: Sequence[str] = (),
        forbidden_substrings: Sequence[str] = (),
    ) -> None:
        self._min_chars = max(0, int(min_chars))
        self._min_headings = max(0, int(min_headings))
        self._min_echarts = max(0, int(min_echarts))
        self._min_mermaid = max(0, int(min_mermaid))
        self._forbid_intercept_comments = bool(forbid_intercept_comments)
        self._required_substrings = tuple(required_substrings)
        self._forbidden_substrings = tuple(forbidden_substrings)

    def validate(self, artifact: bytes | Path | str) -> ArtifactValidationReport:
        text = (
            artifact.decode("utf-8", errors="replace")
            if isinstance(artifact, (bytes, bytearray))
            else (artifact.read_text(encoding="utf-8") if isinstance(artifact, Path) else str(artifact))
        )
        issues: list[ArtifactValidationIssue] = []
        if len(text.strip()) < self._min_chars:
            issues.append(
                ArtifactValidationIssue("error", "MD_TOO_SHORT", f"正文过短: {len(text.strip())} < {self._min_chars}")
            )

        outside_lines, in_fence, echarts_cnt, mermaid_cnt, unclosed_tag = _split_markdown_outside_fences(text)
        if in_fence:
            issues.append(
                ArtifactValidationIssue("error", "MD_UNCLOSED_FENCE", f"存在未闭合的 {unclosed_tag} 代码围栏")
            )

        heading_cnt = len(_HEADING_RE.findall("\n".join(outside_lines)))
        if heading_cnt < self._min_headings:
            issues.append(
                ArtifactValidationIssue(
                    "error",
                    "MD_TOO_FEW_HEADINGS",
                    f"标题数不足: {heading_cnt} < {self._min_headings}",
                )
            )
        if echarts_cnt < self._min_echarts:
            issues.append(
                ArtifactValidationIssue(
                    "error",
                    "MD_TOO_FEW_ECHARTS",
                    f"ECharts 数量不足: {echarts_cnt} < {self._min_echarts}",
                )
            )
        if mermaid_cnt < self._min_mermaid:
            issues.append(
                ArtifactValidationIssue(
                    "error",
                    "MD_TOO_FEW_MERMAID",
                    f"Mermaid 数量不足: {mermaid_cnt} < {self._min_mermaid}",
                )
            )
        if self._forbid_intercept_comments and ("<!-- [已拦截" in text or "<!-- [已过滤" in text):
            issues.append(ArtifactValidationIssue("error", "MD_INTERCEPT_COMMENT", "残留未净化的围栏拦截或过滤注释"))

        for req in self._required_substrings:
            if req not in text:
                issues.append(ArtifactValidationIssue("error", "MD_MISSING_TEXT", f"缺失预期内容: {req}"))
        for forb in self._forbidden_substrings:
            if forb in text:
                issues.append(ArtifactValidationIssue("error", "MD_FORBIDDEN_TEXT", f"包含禁止内容: {forb}"))

        valid = not any(it.severity == "error" for it in issues)
        return ArtifactValidationReport(
            valid=valid,
            artifact_type="markdown",
            issues=tuple(issues),
            metrics={
                "chars": len(text),
                "headingCount": heading_cnt,
                "echartsCount": echarts_cnt,
                "mermaidCount": mermaid_cnt,
            },
        )


class PdfArtifactValidator:
    """分页 PDF 交付产物零外部依赖体检器（验证 `%PDF-` 魔数、`%%EOF` 与最小页数）。"""

    def __init__(self, *, min_bytes: int = 128, min_pages: int = 1) -> None:
        self._min_bytes = max(8, int(min_bytes))
        self._min_pages = max(1, int(min_pages))

    def validate(self, artifact: bytes | Path | str) -> ArtifactValidationReport:
        raw = _read_bytes_input(artifact)
        issues: list[ArtifactValidationIssue] = []
        if not raw.startswith(b"%PDF-"):
            issues.append(ArtifactValidationIssue("error", "PDF_INVALID_MAGIC", "产物不以 %PDF- 开头"))
        if len(raw) < self._min_bytes:
            issues.append(
                ArtifactValidationIssue("error", "PDF_TOO_SMALL", f"PDF 字节过小: {len(raw)} < {self._min_bytes}")
            )
        if b"%%EOF" not in raw[-2048:]:
            issues.append(ArtifactValidationIssue("error", "PDF_MISSING_EOF", "PDF 末尾缺少 %%EOF 标记"))
        page_hits = len(_PDF_PAGE_RE.findall(raw))
        if page_hits < self._min_pages:
            issues.append(
                ArtifactValidationIssue(
                    "error",
                    "PDF_TOO_FEW_PAGES",
                    f"检测到页对象数不足: {page_hits} < {self._min_pages}",
                )
            )

        valid = not any(it.severity == "error" for it in issues)
        return ArtifactValidationReport(
            valid=valid,
            artifact_type="pdf",
            issues=tuple(issues),
            metrics={"sizeBytes": len(raw), "estimatedPageCount": page_hits},
        )


class _LoopbackAssetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.loopback_hits: list[str] = []
        self._in_style = False
        self._style_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        for k, v in attrs:
            if not v:
                continue
            attr_name = k.lower()
            if attr_name in {"href", "src", "srcset", "data", "data-src", "poster", "action", "style"}:
                m = _LOOPBACK_URL_RE.search(v)
                if m is not None:
                    self.loopback_hits.append(f"<{t} {attr_name}>:{m.group(0).strip()}")
        if t == "style":
            self._in_style = True
            self._style_chunks.clear()

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "style" and self._in_style:
            self._in_style = False
            css = "".join(self._style_chunks)
            for m in _LOOPBACK_URL_RE.finditer(css):
                self.loopback_hits.append(f"<style>:{m.group(0).strip()}")
            self._style_chunks.clear()

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self._style_chunks.append(data)


class PreviewHtmlValidator:
    """分页预览 HTML 交付体检器：泛化检出任意端口/IPv6/0.0.0.0 环回资产地址泄漏。"""

    def __init__(
        self,
        *,
        forbid_loopback_assets: bool = True,
        required_substrings: Sequence[str] = (),
        forbidden_substrings: Sequence[str] = (),
    ) -> None:
        self._forbid_loopback = bool(forbid_loopback_assets)
        self._required_substrings = tuple(required_substrings)
        self._forbidden_substrings = tuple(forbidden_substrings)

    def validate(self, artifact: bytes | Path | str) -> ArtifactValidationReport:
        html = (
            artifact.decode("utf-8", errors="replace")
            if isinstance(artifact, (bytes, bytearray))
            else (artifact.read_text(encoding="utf-8") if isinstance(artifact, Path) else str(artifact))
        )
        issues: list[ArtifactValidationIssue] = []
        low = html.lower()
        if "<html" not in low and "<!doctype" not in low and "<body" not in low:
            issues.append(ArtifactValidationIssue("error", "HTML_INVALID_STRUCTURE", "缺少基础 HTML 文档标签"))

        parser = _LoopbackAssetParser()
        parser.feed(html)
        parser.close()
        if self._forbid_loopback and parser.loopback_hits:
            issues.append(
                ArtifactValidationIssue(
                    "error",
                    "HTML_LOOPBACK_ASSET_LEAK",
                    f"检测到未剥离的环回资源地址（共 {len(parser.loopback_hits)} 处，示例: {parser.loopback_hits[0]}）",
                )
            )
        for req in self._required_substrings:
            if req not in html:
                issues.append(ArtifactValidationIssue("error", "HTML_MISSING_TEXT", f"缺失预期内容: {req}"))
        for forb in self._forbidden_substrings:
            if forb in html:
                issues.append(ArtifactValidationIssue("error", "HTML_FORBIDDEN_TEXT", f"包含禁止内容: {forb}"))

        valid = not any(it.severity == "error" for it in issues)
        return ArtifactValidationReport(
            valid=valid,
            artifact_type="preview_html",
            issues=tuple(issues),
            metrics={"chars": len(html), "loopbackHits": list(parser.loopback_hits)},
        )


__all__ = [
    "ArtifactValidationIssue",
    "ArtifactValidationReport",
    "ChartPlaceholderValidator",
    "MarkdownReportValidator",
    "PdfArtifactValidator",
    "PreviewHtmlValidator",
    "XlsxArtifactValidator",
    "_is_empty_chart_option",
]