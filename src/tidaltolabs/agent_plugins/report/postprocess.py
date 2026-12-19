"""基于严格 CommonMark 围栏状态机的深度报告 Markdown 单趟后处理纯函数管线。"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

# CommonMark 规范：仅 0~3 空格缩进的反引号或波浪号开启/闭合围栏（4 空格及以上属于缩进代码块）
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})([^\r\n]*)$")
_ATX_HEADING_NO_SPACE_RE = re.compile(r"^([ ]{0,3}#{1,6})([^\s#].*)$")
_ATX_HEADING_BOLD_RE = re.compile(r"^([ ]{0,3}#{1,6}[ ]+)\*\*(.+?)\*\*\s*$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")

_DEFAULT_BOILERPLATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:注|说明|提示)[:：]\s*以上(?:内容|分析|报告).*?(?:仅供参考|自动生成).*$", re.IGNORECASE),
    re.compile(r"^\s*如果您?(?:需要|想)进一步(?:了解|展开|导出).*$", re.IGNORECASE),
)

_MERMAID_DANGEROUS_BLOCK_RE = re.compile(
    r"<(?:script|style|iframe|object|embed)\b[^>]*>.*?</(?:script|style|iframe|object|embed)\s*>",
    re.IGNORECASE | re.DOTALL,
)
_MERMAID_DANGEROUS_HTML_RE = re.compile(r"</?(?:script|iframe|object|embed|style|link)[^>]*>", re.IGNORECASE)


@dataclass(frozen=True)
class MarkdownSegment:
    """CommonMark 块级扫描后的只读片段（普通正文 vs 严格围栏块）。"""

    kind: Literal["prose", "fence"]
    lines: tuple[str, ...]
    fence_open: str = ""
    fence_close: str = ""
    fence_indent: str = ""
    fence_char: str = ""
    fence_len: int = 0
    fence_lang: str = ""
    is_indented_code: bool = False


def split_commonmark_blocks(markdown_text: str) -> list[MarkdownSegment]:
    """严格按 CommonMark 规范切分正文与代码围栏（仅识别 0~3 空格开合、同类且等长以上闭合符）。"""
    if not markdown_text:
        return []
    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments: list[MarkdownSegment] = []

    prose_buf: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_lang = ""
    fence_indent = ""
    fence_open = ""
    fence_body: list[str] = []

    def _flush_prose() -> None:
        if prose_buf:
            segments.append(MarkdownSegment(kind="prose", lines=tuple(prose_buf)))
            prose_buf.clear()

    for line in lines:
        if not in_fence:
            m = _FENCE_OPEN_RE.match(line)
            if m is not None:
                marker, info = m.group(1), m.group(2)
                if marker[0] == "`" and "`" in info:
                    prose_buf.append(line)
                    continue
                _flush_prose()
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                fence_open = line
                leading = len(line) - len(line.lstrip(" "))
                fence_indent = " " * min(leading, 3)
                fence_lang = info.strip().split()[0] if info.strip() else ""
                fence_body = []
                continue
            prose_buf.append(line)
            continue

        stripped = line.lstrip(" ")
        leading = len(line) - len(stripped)
        tail = stripped.rstrip(" \t")
        if leading <= 3 and len(tail) >= fence_len and all(ch == fence_char for ch in tail):
            segments.append(
                MarkdownSegment(
                    kind="fence",
                    lines=tuple(fence_body),
                    fence_open=fence_open,
                    fence_close=line,
                    fence_indent=fence_indent,
                    fence_char=fence_char,
                    fence_len=fence_len,
                    fence_lang=fence_lang,
                )
            )
            in_fence = False
            fence_body = []
            continue
        fence_body.append(line)

    if in_fence:
        segments.append(
            MarkdownSegment(
                kind="fence",
                lines=tuple(fence_body),
                fence_open=fence_open,
                fence_close="",
                fence_indent=fence_indent,
                fence_char=fence_char,
                fence_len=fence_len,
                fence_lang=fence_lang,
            )
        )
    _flush_prose()
    return segments


def _reassemble_blocks(segments: Sequence[MarkdownSegment]) -> str:
    out: list[str] = []
    for seg in segments:
        if seg.kind == "prose":
            out.extend(seg.lines)
        else:
            out.append(seg.fence_open)
            out.extend(seg.lines)
            if seg.fence_close:
                out.append(seg.fence_close)
            elif seg.fence_char and seg.fence_len:
                out.append(f"{seg.fence_indent}{seg.fence_char * seg.fence_len}")
    return "\n".join(out)


def _is_indented_code_line(line: str, prev_blank: bool) -> bool:
    """CommonMark 4 空格或 Tab 缩进代码块判定（严禁误改其内部字面 `#` 或 `|`）。"""
    return prev_blank and (line.startswith("    ") or line.startswith("\t"))


def _compute_indented_mask(raw_lines: Sequence[str]) -> list[bool]:
    """标记普通正文段中的 4 空格/Tab 缩进代码块行。"""
    indented = [False] * len(raw_lines)
    prev_blank = True
    in_ind = False
    for i, ln in enumerate(raw_lines):
        if not ln.strip():
            in_ind = False
            prev_blank = True
            continue
        if (in_ind and (ln.startswith("    ") or ln.startswith("\t"))) or _is_indented_code_line(ln, prev_blank):
            in_ind = True
            prev_blank = False
            indented[i] = True
            continue
        in_ind = False
        prev_blank = False
    return indented


def _is_table_row(line: str) -> bool:
    """判断单行是否具备明确 GFM 表格行特征（支持无外竖线两列表，防误吞普通正文）。"""
    s = line.strip()
    if not s or s.startswith(("#", ">", "- ", "* ", "+ ")):
        return False
    return "|" in s


def _table_cell_count(line: str) -> int:
    s = line.strip()
    return len([c for c in s.strip("|").split("|")])


def _is_table_separator(line: str) -> bool:
    s = line.strip()
    if "|" not in s:
        return False
    parts = [c.strip() for c in s.strip("|").split("|")]
    return len(parts) >= 2 and all(_TABLE_SEP_CELL_RE.match(p) for p in parts)


def _process_prose_lines(
    raw_lines: Sequence[str],
    *,
    normalize_headings: bool,
    repair_tables: bool,
    boilerplate_patterns: Sequence[re.Pattern[str]] | None,
) -> tuple[str, ...]:
    """对单个正文段执行标题归一化、表格修复与尾部废话裁剪（零额外 CommonMark 切分）。"""
    indented = _compute_indented_mask(raw_lines)
    lines = list(raw_lines)
    n = len(lines)

    if normalize_headings:
        for i in range(n):
            if indented[i] or not lines[i].strip():
                continue
            fixed = _ATX_HEADING_NO_SPACE_RE.sub(r"\1 \2", lines[i])
            lines[i] = _ATX_HEADING_BOLD_RE.sub(r"\1\2", fixed)

    if repair_tables:
        in_table = [False] * n
        for i in range(n):
            if indented[i] or not _is_table_separator(lines[i]):
                continue
            in_table[i] = True
            sep_cols = _table_cell_count(lines[i])
            # 向上追溯相邻表头行（最多跨 1 个空行，且列数须与分隔行对齐）
            up = i - 1
            if up >= 0 and not lines[up].strip():
                up -= 1
            if (
                up >= 0
                and not indented[up]
                and _is_table_row(lines[up])
                and _table_cell_count(lines[up]) == sep_cols
            ):
                in_table[up] = True
            # 向下追溯连续数据行（最多跨 1 个空行，且空行后续行必须严格具备表格特征，避免吞并含单个 `|` 的普通正文）
            down = i + 1
            while down < n:
                if not lines[down].strip():
                    nxt = down + 1
                    if nxt < n and not lines[nxt].strip():
                        break
                    if nxt < n and not indented[nxt] and _is_table_row(lines[nxt]):
                        nxt_s = lines[nxt].strip()
                        has_outer_pipe = nxt_s.startswith("|")
                        ends_like_sentence = nxt_s.endswith(("。", "！", "？", ".", "!", "?"))
                        strict_pipe_cols = (
                            nxt_s.count("|") >= 2
                            and _table_cell_count(lines[nxt]) == sep_cols
                            and not ends_like_sentence
                        )
                        if has_outer_pipe or strict_pipe_cols:
                            down = nxt
                            continue
                    break
                if indented[down] or not _is_table_row(lines[down]):
                    break
                in_table[down] = True
                down += 1

        repaired: list[str] = []
        last_was_table = False
        for idx, ln in enumerate(lines):
            if not ln.strip():
                nxt = idx + 1
                if last_was_table and nxt < n and lines[nxt].strip() and in_table[nxt] and not indented[nxt]:
                    continue
                last_was_table = False
                repaired.append(ln)
                continue
            if not in_table[idx]:
                last_was_table = False
                repaired.append(ln)
                continue
            last_was_table = True
            s = ln.strip()
            if not s.startswith("|"):
                s = f"| {s}"
            if not s.endswith("|"):
                s = f"{s} |"
            parts = [c.strip() for c in s.strip("|").split("|")]
            if len(parts) >= 2 and all(_TABLE_SEP_CELL_RE.match(p) for p in parts):
                s = "| " + " | ".join(parts) + " |"
            repaired.append(s)
        lines = repaired
        indented = _compute_indented_mask(lines)

    if boilerplate_patterns is not None:
        kept: list[str] = []
        for idx, ln in enumerate(lines):
            if not indented[idx] and ln.strip() and any(p.match(ln) for p in boilerplate_patterns):
                continue
            kept.append(ln)
        lines = kept

    return tuple(lines)


def normalize_report_headings_outside_fences(markdown_text: str) -> str:
    """纯函数 1：仅在围栏与 4 空格代码块外归一化 ATX 标题（补空格、去多余粗体包裹）。"""
    if not markdown_text:
        return ""
    out_segs = [
        seg
        if seg.kind == "fence"
        else MarkdownSegment(
            kind="prose",
            lines=_process_prose_lines(
                seg.lines,
                normalize_headings=True,
                repair_tables=False,
                boilerplate_patterns=None,
            ),
        )
        for seg in split_commonmark_blocks(markdown_text)
    ]
    return _reassemble_blocks(out_segs)


def strip_meta_boilerplate_outside_fences(
    markdown_text: str,
    *,
    patterns: Sequence[re.Pattern[str] | str] = (),
) -> str:
    """纯函数 2：仅在围栏外裁剪模型尾部废话/声明模板（不修改代码块与示例）。"""
    if not markdown_text:
        return ""
    compiled = [
        *_DEFAULT_BOILERPLATE_PATTERNS,
        *(re.compile(p, re.IGNORECASE) if isinstance(p, str) else p for p in patterns),
    ]
    out_segs = [
        seg
        if seg.kind == "fence"
        else MarkdownSegment(
            kind="prose",
            lines=_process_prose_lines(
                seg.lines,
                normalize_headings=False,
                repair_tables=False,
                boilerplate_patterns=compiled,
            ),
        )
        for seg in split_commonmark_blocks(markdown_text)
    ]
    return _reassemble_blocks(out_segs).strip("\n") + ("\n" if markdown_text.endswith("\n") else "")


def repair_markdown_tables_outside_fences(markdown_text: str) -> str:
    """纯函数 3：仅在确认属 GFM 表格区段时修复单空行断行与竖线，绝不吞正文或误伤缩进代码。"""
    if not markdown_text:
        return ""
    out_segs = [
        seg
        if seg.kind == "fence"
        else MarkdownSegment(
            kind="prose",
            lines=_process_prose_lines(
                seg.lines,
                normalize_headings=False,
                repair_tables=True,
                boilerplate_patterns=None,
            ),
        )
        for seg in split_commonmark_blocks(markdown_text)
    ]
    return _reassemble_blocks(out_segs)


def _process_mermaid_segment(
    seg: MarkdownSegment,
    *,
    invalid_fence_policy: Literal["comment", "drop", "keep"],
    strict_validate: bool,
) -> tuple[MarkdownSegment | None, bool]:
    """清洗与可选校验单个 Mermaid 围栏，返回 `(输出片段或None, 是否有效图)`。"""
    body = "\n".join(seg.lines)
    cleaned_body = _MERMAID_DANGEROUS_BLOCK_RE.sub("", body)
    cleaned_body = _MERMAID_DANGEROUS_HTML_RE.sub("", cleaned_body)
    try:
        from tidaltolabs.markdown_mermaid import MermaidDiagramError, normalize_mermaid_code
    except ImportError:
        if strict_validate:
            raise
        return (
            MarkdownSegment(
                kind="fence",
                lines=tuple(cleaned_body.splitlines()),
                fence_open=seg.fence_open,
                fence_close=seg.fence_close,
                fence_indent=seg.fence_indent,
                fence_char=seg.fence_char,
                fence_len=seg.fence_len,
                fence_lang=seg.fence_lang,
            ),
            True,
        )

    try:
        _, normalized = normalize_mermaid_code(cleaned_body)
        return (
            MarkdownSegment(
                kind="fence",
                lines=tuple(str(normalized).splitlines()),
                fence_open=f"{seg.fence_indent}{seg.fence_char * seg.fence_len}mermaid",
                fence_close=seg.fence_close,
                fence_indent=seg.fence_indent,
                fence_char=seg.fence_char,
                fence_len=seg.fence_len,
                fence_lang=seg.fence_lang,
            ),
            True,
        )
    except MermaidDiagramError:
        if invalid_fence_policy == "drop":
            return None, False
        if invalid_fence_policy == "comment":
            return MarkdownSegment(kind="prose", lines=("<!-- [已拦截不合规 Mermaid 结构图] -->",)), False
        return (
            MarkdownSegment(
                kind="fence",
                lines=tuple(cleaned_body.splitlines()),
                fence_open=seg.fence_open,
                fence_close=seg.fence_close,
                fence_indent=seg.fence_indent,
                fence_char=seg.fence_char,
                fence_len=seg.fence_len,
                fence_lang=seg.fence_lang,
            ),
            False,
        )


def fix_mermaid_fences(
    markdown_text: str,
    *,
    invalid_fence_policy: Literal["comment", "drop", "keep"] = "keep",
) -> str:
    """纯函数 4：对严格围栏状态机内的 `mermaid` 块剥离危险 HTML 并按策略处理解析异常。"""
    if not markdown_text:
        return ""
    out_segs: list[MarkdownSegment] = []
    for seg in split_commonmark_blocks(markdown_text):
        if seg.kind != "fence" or seg.fence_lang.lower() != "mermaid":
            out_segs.append(seg)
            continue
        new_seg, _ = _process_mermaid_segment(
            seg,
            invalid_fence_policy=invalid_fence_policy,
            strict_validate=False,
        )
        if new_seg is not None:
            out_segs.append(new_seg)
    return _reassemble_blocks(out_segs)


def _is_zero_or_null(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val) == 0.0
    return False


def _collect_numeric_points(seq: Any, out: list[float]) -> None:
    if isinstance(seq, (int, float)) and not isinstance(seq, bool):
        out.append(float(seq))
        return
    if isinstance(seq, Mapping):
        if "value" in seq:
            _collect_numeric_points(seq["value"], out)
        return
    if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes)):
        for it in seq:
            if isinstance(it, (int, float)) and not isinstance(it, bool):
                out.append(float(it))
            elif isinstance(it, Mapping) and "value" in it:
                _collect_numeric_points(it["value"], out)


def _is_zero_series_echarts_spec(spec: Any) -> bool:
    """识别全零图：优先直接返回 `markdown_echarts.is_all_zero_option` 判定结果，不双跑本地兜底。"""
    if not isinstance(spec, Mapping):
        return False
    opt = spec.get("option") if isinstance(spec.get("option"), Mapping) else spec
    if not isinstance(opt, Mapping):
        return False
    if "series" in opt or "dataset" in opt or "value" in opt:
        try:
            from tidaltolabs.markdown_echarts import is_all_zero_option

            return bool(is_all_zero_option(dict(spec), treat_empty_as_zero=True))
        except (ImportError, TypeError):
            pass

    numeric_vals: list[float] = []
    has_data_container = False

    series = opt.get("series")
    if isinstance(series, Sequence) and not isinstance(series, (str, bytes)):
        for s in series:
            if not isinstance(s, Mapping):
                continue
            stype = str(s.get("type") or "").lower()
            for edge_key in ("links", "edges"):
                edges = s.get(edge_key)
                if isinstance(edges, Sequence) and not isinstance(edges, (str, bytes)):
                    has_data_container = True
                    for ed in edges:
                        if isinstance(ed, Mapping) and "value" in ed:
                            _collect_numeric_points(ed["value"], numeric_vals)
            if "data" in s:
                data_items = s.get("data")
                if stype in {"sankey", "graph"} and ("links" in s or "edges" in s):
                    _collect_numeric_points(data_items, numeric_vals)
                    continue
                has_data_container = True
                if isinstance(data_items, Sequence) and not isinstance(data_items, (str, bytes)):
                    for pt in data_items:
                        if isinstance(pt, Mapping) and "value" in pt:
                            _collect_numeric_points(pt["value"], numeric_vals)
                        elif isinstance(pt, (list, tuple)):
                            _collect_numeric_points(pt, numeric_vals)
                        elif isinstance(pt, (int, float)) and not isinstance(pt, bool):
                            numeric_vals.append(float(pt))

    raw_ds = opt.get("dataset")
    ds_list: Sequence[Any] = (
        raw_ds
        if isinstance(raw_ds, Sequence) and not isinstance(raw_ds, (str, bytes))
        else ([raw_ds] if raw_ds else [])
    )
    for ds in ds_list:
        if not isinstance(ds, Mapping):
            continue
        src = ds.get("source")
        if isinstance(src, Mapping):
            has_data_container = True
            for col_vals in src.values():
                _collect_numeric_points(col_vals, numeric_vals)
            continue
        if not isinstance(src, Sequence) or isinstance(src, (str, bytes)):
            continue
        has_data_container = True
        if not src:
            continue
        if all(isinstance(row, Mapping) for row in src):
            for row in src:
                for val in row.values():
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        numeric_vals.append(float(val))
        elif all(isinstance(row, Sequence) and not isinstance(row, (str, bytes)) for row in src):
            has_str_in_first = any(isinstance(c, str) for c in src[0])
            data_rows = src[1:] if len(src) > 1 and has_str_in_first else src
            for row in data_rows:
                for cell in row:
                    if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                        numeric_vals.append(float(cell))
        else:
            _collect_numeric_points(src, numeric_vals)

    if not has_data_container:
        return False
    if not numeric_vals:
        return True
    return all(_is_zero_or_null(v) for v in numeric_vals)


def _process_echarts_segment(
    seg: MarkdownSegment,
    *,
    drop_zero_series: bool,
    policy: Literal["comment", "drop", "keep"],
    strict_validate: bool,
) -> tuple[MarkdownSegment | None, bool]:
    """解析、校验并过滤单个 ECharts 围栏，返回 `(输出片段或None, 是否有效保留图表)`。"""
    import yaml

    raw_body = "\n".join(seg.lines)
    if strict_validate:
        from tidaltolabs.markdown_echarts import EChartsFenceError, parse_echarts_fence

        try:
            parse_echarts_fence(raw_body)
        except EChartsFenceError:
            if policy == "drop":
                return None, False
            if policy == "comment":
                return MarkdownSegment(kind="prose", lines=("<!-- [已拦截不合规 ECharts 图表围栏] -->",)), False
            return seg, False

    parsed: Any = None
    valid_yaml = True
    try:
        parsed = yaml.safe_load(raw_body)
    except yaml.YAMLError:
        valid_yaml = False

    if not valid_yaml or not isinstance(parsed, Mapping):
        if policy == "drop":
            return None, False
        if policy == "comment":
            return MarkdownSegment(kind="prose", lines=("<!-- [已拦截不合规 ECharts 围栏：配置语法无效] -->",)), False
        return seg, False

    if drop_zero_series and _is_zero_series_echarts_spec(parsed):
        if policy == "comment":
            return MarkdownSegment(kind="prose", lines=("<!-- [已过滤全零/空数据 ECharts 图表] -->",)), False
        return None, False

    return seg, True


def audit_and_filter_echarts_fences(
    markdown_text: str,
    *,
    drop_zero_series: bool = True,
    policy: Literal["comment", "drop", "keep"] = "comment",
) -> tuple[str, int]:
    """纯函数 5：结合 `dataset.source` 全零图识别清洗异常 `echarts` 围栏，返回 `(新正文, 保留图表数)`。"""
    if not markdown_text:
        return "", 0
    out_segs: list[MarkdownSegment] = []
    kept_charts = 0
    for seg in split_commonmark_blocks(markdown_text):
        if seg.kind != "fence" or seg.fence_lang.lower() != "echarts":
            out_segs.append(seg)
            continue
        new_seg, kept = _process_echarts_segment(
            seg,
            drop_zero_series=drop_zero_series,
            policy=policy,
            strict_validate=False,
        )
        if kept:
            kept_charts += 1
        if new_seg is not None:
            out_segs.append(new_seg)
    return _reassemble_blocks(out_segs), kept_charts


def process_report_markdown_single_pass(
    markdown_text: str,
    *,
    extra_boilerplate_patterns: Sequence[re.Pattern[str] | str] = (),
    drop_zero_series_echarts: bool = True,
    invalid_fence_policy: Literal["comment", "drop", "keep"] = "comment",
    strict_validate_fences: bool = True,
    custom_hooks: Sequence[Callable[[str], str]] = (),
) -> tuple[str, int, int]:
    """单趟 CommonMark 后处理管线：`split_commonmark_blocks` 仅调用 1 次。

    同步完成标题归一化、GFM 表格修复、Mermaid/ECharts 校验清洗与尾部废话裁剪，
    返回 `(净化正文, 保留图表数, 保留 Mermaid 数)`。
    """
    if not markdown_text:
        return "", 0, 0
    if strict_validate_fences:
        try:
            import importlib

            importlib.import_module("tidaltolabs.markdown_echarts")
            importlib.import_module("tidaltolabs.markdown_mermaid")
        except ImportError as exc:
            from tidaltolabs.agent_core import CoreError

            raise CoreError(
                "REPORT_DEPENDENCY_MISSING",
                "缺少报告图表校验依赖，请执行 `pip install tidaltolabs-agent-plugins[report]`。",
                status_code=500,
            ) from exc

    compiled = [
        *_DEFAULT_BOILERPLATE_PATTERNS,
        *(re.compile(p, re.IGNORECASE) if isinstance(p, str) else p for p in extra_boilerplate_patterns),
    ]
    segments = split_commonmark_blocks(markdown_text)
    out_segs: list[MarkdownSegment] = []
    valid_echarts = 0
    valid_mermaid = 0

    for seg in segments:
        if seg.kind == "prose":
            processed_lines = _process_prose_lines(
                seg.lines,
                normalize_headings=True,
                repair_tables=True,
                boilerplate_patterns=compiled,
            )
            out_segs.append(MarkdownSegment(kind="prose", lines=processed_lines))
            continue
        lang_low = seg.fence_lang.lower()
        if lang_low == "echarts":
            new_seg, kept = _process_echarts_segment(
                seg,
                drop_zero_series=drop_zero_series_echarts,
                policy=invalid_fence_policy,
                strict_validate=strict_validate_fences,
            )
            if kept:
                valid_echarts += 1
            if new_seg is not None:
                out_segs.append(new_seg)
        elif lang_low == "mermaid":
            new_seg, ok = _process_mermaid_segment(
                seg,
                invalid_fence_policy=invalid_fence_policy,
                strict_validate=strict_validate_fences,
            )
            if ok:
                valid_mermaid += 1
            if new_seg is not None:
                out_segs.append(new_seg)
        else:
            out_segs.append(seg)

    text = _reassemble_blocks(out_segs).strip("\n") + ("\n" if markdown_text.endswith("\n") else "")
    for fn in custom_hooks:
        text = fn(text)
    return text, valid_echarts, valid_mermaid


def post_process_report_markdown(
    markdown_text: str,
    *,
    extra_boilerplate_patterns: Sequence[re.Pattern[str] | str] = (),
    drop_zero_series_echarts: bool = True,
    invalid_fence_policy: Literal["comment", "drop", "keep"] = "comment",
    custom_hooks: Sequence[Callable[[str], str]] = (),
) -> str:
    """纯函数 6：单趟编排报告 Markdown 后处理（兼容原函数签名）。"""
    text, _, _ = process_report_markdown_single_pass(
        markdown_text,
        extra_boilerplate_patterns=extra_boilerplate_patterns,
        drop_zero_series_echarts=drop_zero_series_echarts,
        invalid_fence_policy=invalid_fence_policy,
        strict_validate_fences=False,
        custom_hooks=custom_hooks,
    )
    return text


__all__ = [
    "MarkdownSegment",
    "audit_and_filter_echarts_fences",
    "fix_mermaid_fences",
    "normalize_report_headings_outside_fences",
    "post_process_report_markdown",
    "process_report_markdown_single_pass",
    "repair_markdown_tables_outside_fences",
    "split_commonmark_blocks",
    "strip_meta_boilerplate_outside_fences",
]
