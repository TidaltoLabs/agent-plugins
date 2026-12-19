"""基于严格 CommonMark 围栏状态机的深度报告 Markdown 后处理纯函数管线（无业务硬编码）。"""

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
                # CommonMark 规范：反引号围栏的 info string 不可再包含反引号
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
        if (
            leading <= 3
            and len(tail) >= fence_len
            and all(ch == fence_char for ch in tail)
        ):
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


def normalize_report_headings_outside_fences(markdown_text: str) -> str:
    """纯函数 1：仅在围栏与 4 空格代码块外归一化 ATX 标题（补空格、去多余粗体包裹）。"""
    if not markdown_text:
        return ""
    out_segs: list[MarkdownSegment] = []
    for seg in split_commonmark_blocks(markdown_text):
        if seg.kind == "fence":
            out_segs.append(seg)
            continue
        new_lines: list[str] = []
        in_indented = False
        prev_blank = True
        for ln in seg.lines:
            if not ln.strip():
                in_indented = False
                prev_blank = True
                new_lines.append(ln)
                continue
            if (in_indented and (ln.startswith("    ") or ln.startswith("\t"))) or _is_indented_code_line(
                ln, prev_blank
            ):
                in_indented = True
                prev_blank = False
                new_lines.append(ln)
                continue
            in_indented = False
            prev_blank = False
            fixed = _ATX_HEADING_NO_SPACE_RE.sub(r"\1 \2", ln)
            fixed = _ATX_HEADING_BOLD_RE.sub(r"\1\2", fixed)
            new_lines.append(fixed)
        out_segs.append(MarkdownSegment(kind="prose", lines=tuple(new_lines)))
    return _reassemble_blocks(out_segs)


def strip_meta_boilerplate_outside_fences(
    markdown_text: str,
    *,
    patterns: Sequence[re.Pattern[str] | str] = (),
) -> str:
    """纯函数 2：仅在围栏外裁剪模型尾部废话/声明模板（不修改代码块与示例）。"""
    if not markdown_text:
        return ""
    compiled: list[re.Pattern[str]] = list(_DEFAULT_BOILERPLATE_PATTERNS)
    for pat in patterns:
        compiled.append(re.compile(pat, re.IGNORECASE) if isinstance(pat, str) else pat)

    out_segs: list[MarkdownSegment] = []
    for seg in split_commonmark_blocks(markdown_text):
        if seg.kind == "fence":
            out_segs.append(seg)
            continue
        kept: list[str] = []
        in_indented = False
        prev_blank = True
        for ln in seg.lines:
            if not ln.strip():
                in_indented = False
                prev_blank = True
                kept.append(ln)
                continue
            if (in_indented and (ln.startswith("    ") or ln.startswith("\t"))) or _is_indented_code_line(
                ln, prev_blank
            ):
                in_indented = True
                prev_blank = False
                kept.append(ln)
                continue
            in_indented = False
            prev_blank = False
            if any(p.match(ln) for p in compiled):
                continue
            kept.append(ln)
        out_segs.append(MarkdownSegment(kind="prose", lines=tuple(kept)))
    return _reassemble_blocks(out_segs).strip("\n") + ("\n" if markdown_text.endswith("\n") else "")


def _is_table_row(line: str) -> bool:
    s = line.strip()
    return "|" in s and not s.startswith("#") and not s.startswith(">")


def _is_table_separator(line: str) -> bool:
    s = line.strip()
    if "|" not in s:
        return False
    parts = [c.strip() for c in s.strip("|").split("|")]
    return len(parts) >= 2 and all(_TABLE_SEP_CELL_RE.match(p) for p in parts)


def repair_markdown_tables_outside_fences(markdown_text: str) -> str:
    """纯函数 3：仅在确认属 GFM 表格区段时修复中间断行、补齐首尾竖线及分隔行，绝不误伤缩进代码或普通正文。"""
    if not markdown_text:
        return ""
    out_segs: list[MarkdownSegment] = []
    for seg in split_commonmark_blocks(markdown_text):
        if seg.kind == "fence":
            out_segs.append(seg)
            continue
        raw_lines = list(seg.lines)
        n = len(raw_lines)
        # 先标记每个非缩进代码块行是否处于真实 GFM 表格区间内（以含 >=2 列分隔行作为锚点）
        indented = [False] * n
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

        in_table = [False] * n
        for i in range(n):
            if indented[i] or not _is_table_separator(raw_lines[i]):
                continue
            in_table[i] = True
            # 向上追溯相邻表头行（最多跳过 1 个空行）
            up = i - 1
            while up >= 0 and not raw_lines[up].strip():
                up -= 1
            if up >= 0 and not indented[up] and _is_table_row(raw_lines[up]):
                in_table[up] = True
            # 向下追溯连续数据行（可跨越中间误插空行）
            down = i + 1
            while down < n:
                if not raw_lines[down].strip():
                    nxt = down + 1
                    while nxt < n and not raw_lines[nxt].strip():
                        nxt += 1
                    if nxt < n and not indented[nxt] and _is_table_row(raw_lines[nxt]):
                        down = nxt
                        continue
                    break
                if indented[down] or not _is_table_row(raw_lines[down]):
                    break
                in_table[down] = True
                down += 1

        repaired: list[str] = []
        last_was_table = False
        for idx, ln in enumerate(raw_lines):
            if not ln.strip():
                nxt = idx + 1
                while nxt < n and not raw_lines[nxt].strip():
                    nxt += 1
                if last_was_table and nxt < n and in_table[nxt] and not indented[nxt]:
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
        out_segs.append(MarkdownSegment(kind="prose", lines=tuple(repaired)))
    return _reassemble_blocks(out_segs)


def fix_mermaid_fences(markdown_text: str) -> str:
    """纯函数 4：对严格围栏状态机内的 `mermaid` 块剥离危险 HTML 并解包返回规范化文本。"""
    if not markdown_text:
        return ""
    norm_fn: Callable[[str], str] | None = None
    try:
        from tidaltolabs.markdown_mermaid import MermaidDiagramError, normalize_mermaid_code

        def _try_norm(body: str) -> str:
            try:
                # normalize_mermaid_code 返回 (diagram_type, normalized_code) 元组，必须解包取第二项
                _, normalized = normalize_mermaid_code(body)
                return str(normalized)
            except MermaidDiagramError:
                return body

        norm_fn = _try_norm
    except ImportError:
        norm_fn = None

    out_segs: list[MarkdownSegment] = []
    for seg in split_commonmark_blocks(markdown_text):
        if seg.kind != "fence" or seg.fence_lang.lower() != "mermaid":
            out_segs.append(seg)
            continue
        body = "\n".join(seg.lines)
        cleaned_body = _MERMAID_DANGEROUS_BLOCK_RE.sub("", body)
        cleaned_body = _MERMAID_DANGEROUS_HTML_RE.sub("", cleaned_body)
        if norm_fn is not None:
            cleaned_body = norm_fn(cleaned_body)
        out_segs.append(
            MarkdownSegment(
                kind="fence",
                lines=tuple(cleaned_body.splitlines()),
                fence_open=seg.fence_open,
                fence_close=seg.fence_close,
                fence_indent=seg.fence_indent,
                fence_char=seg.fence_char,
                fence_len=seg.fence_len,
                fence_lang=seg.fence_lang,
            )
        )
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
    """识别 series[].data/links 与 dataset.source（对象/列式/二维/一维）全零图。

    优先委托 `tidaltolabs.markdown_echarts.is_all_zero_option(spec, treat_empty_as_zero=True)`
    （0.8.0+ 已统一收口全形态与空序列语义），缺失该可选依赖时自动回退本地实现。
    """
    if not isinstance(spec, Mapping):
        return False
    opt = spec.get("option") if isinstance(spec.get("option"), Mapping) else spec
    if not isinstance(opt, Mapping):
        return False
    # 仅在存在真实数据容器时才委托上游判断，防止空对象/仅标题配置被 treat_empty_as_zero 误判
    if "series" in opt or "dataset" in opt or "value" in opt:
        try:
            from tidaltolabs.markdown_echarts import is_all_zero_option

            if is_all_zero_option(dict(spec), treat_empty_as_zero=True):
                return True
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
            # 关系/桑基图的数值通常承载于 links / edges
            for edge_key in ("links", "edges"):
                edges = s.get(edge_key)
                if isinstance(edges, Sequence) and not isinstance(edges, (str, bytes)):
                    has_data_container = True
                    for ed in edges:
                        if isinstance(ed, Mapping) and "value" in ed:
                            _collect_numeric_points(ed["value"], numeric_vals)
            if "data" in s:
                data_items = s.get("data")
                # sankey / graph 节点 data 通常只有 name 不含 value，若已有 links/edges 则不凭空 data 误判为空图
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
            # 形态 C：列式对象 {"category": ["A", "B"], "value": [0, 0]}
            has_data_container = True
            for col_vals in src.values():
                _collect_numeric_points(col_vals, numeric_vals)
            continue
        if not isinstance(src, Sequence) or isinstance(src, (str, bytes)):
            continue
        has_data_container = True
        if not src:
            continue
        # 形态 A：对象行数组 [{"dept": "A", "amount": 0}, ...]
        if all(isinstance(row, Mapping) for row in src):
            for row in src:
                for val in row.values():
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        numeric_vals.append(float(val))
        # 形态 B：二维表格（首行可含字符串与年份整数混合表头，如 ["产品", 2024, 2025]）
        elif all(isinstance(row, Sequence) and not isinstance(row, (str, bytes)) for row in src):
            has_str_in_first = any(isinstance(c, str) for c in src[0])
            data_rows = src[1:] if len(src) > 1 and has_str_in_first else src
            for row in data_rows:
                for cell in row:
                    if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                        numeric_vals.append(float(cell))
        # 形态 D：一维点/数值序列 [10, 20, 30] 或 [{"value": 10}, ...]
        else:
            _collect_numeric_points(src, numeric_vals)

    if not has_data_container:
        return False
    if not numeric_vals:
        return True
    return all(_is_zero_or_null(v) for v in numeric_vals)


def audit_and_filter_echarts_fences(
    markdown_text: str,
    *,
    drop_zero_series: bool = True,
    policy: Literal["comment", "drop"] = "comment",
) -> tuple[str, int]:
    """纯函数 5：结合 `dataset.source` 全零图识别清洗异常 `echarts` 围栏，返回 `(新正文, 保留图表数)`。"""
    if not markdown_text:
        return "", 0
    import yaml

    out_segs: list[MarkdownSegment] = []
    kept_charts = 0

    for seg in split_commonmark_blocks(markdown_text):
        if seg.kind != "fence" or seg.fence_lang.lower() != "echarts":
            out_segs.append(seg)
            continue
        raw_body = "\n".join(seg.lines)
        parsed: Any = None
        valid_yaml = True
        try:
            parsed = yaml.safe_load(raw_body)
        except yaml.YAMLError:
            valid_yaml = False

        if not valid_yaml or not isinstance(parsed, Mapping):
            if policy == "comment":
                out_segs.append(
                    MarkdownSegment(kind="prose", lines=("<!-- [已拦截不合规 ECharts 围栏：配置语法无效] -->",))
                )
            continue

        if drop_zero_series and _is_zero_series_echarts_spec(parsed):
            if policy == "comment":
                out_segs.append(
                    MarkdownSegment(kind="prose", lines=("<!-- [已过滤全零/空数据 ECharts 图表] -->",))
                )
            continue

        kept_charts += 1
        out_segs.append(seg)

    return _reassemble_blocks(out_segs), kept_charts


def post_process_report_markdown(
    markdown_text: str,
    *,
    extra_boilerplate_patterns: Sequence[re.Pattern[str] | str] = (),
    drop_zero_series_echarts: bool = True,
    invalid_fence_policy: Literal["comment", "drop"] = "comment",
    custom_hooks: Sequence[Callable[[str], str]] = (),
) -> str:
    """纯函数 6：按严格固定管线编排报告 Markdown 后处理（不误改缩进代码与嵌套围栏）。"""
    if not markdown_text:
        return ""
    text = normalize_report_headings_outside_fences(markdown_text)
    text = repair_markdown_tables_outside_fences(text)
    text = fix_mermaid_fences(text)
    text, _ = audit_and_filter_echarts_fences(
        text,
        drop_zero_series=drop_zero_series_echarts,
        policy=invalid_fence_policy,
    )
    text = strip_meta_boilerplate_outside_fences(text, patterns=extra_boilerplate_patterns)
    for fn in custom_hooks:
        text = fn(text)
    return text


__all__ = [
    "MarkdownSegment",
    "audit_and_filter_echarts_fences",
    "fix_mermaid_fences",
    "normalize_report_headings_outside_fences",
    "post_process_report_markdown",
    "repair_markdown_tables_outside_fences",
    "split_commonmark_blocks",
    "strip_meta_boilerplate_outside_fences",
]