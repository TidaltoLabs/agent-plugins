"""Mermaid / ECharts / stat 围栏校验修复与跨生态图表载荷归一化纯函数。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

_MERMAID_DANGEROUS_BLOCK_RE = re.compile(
    r"<(?:script|style|iframe|object|embed)\b[^>]*>.*?</(?:script|style|iframe|object|embed)\s*>",
    re.IGNORECASE | re.DOTALL,
)
_MERMAID_DANGEROUS_HTML_RE = re.compile(r"</?(?:script|iframe|object|embed|style|link)[^>]*>", re.IGNORECASE)
_INNER_FENCE_LINE_RE = re.compile(r"^\s*(?:`{3,}|~{3,})[^\r\n]*$")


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


def _strip_outer_fence_lines(yaml_fence: str) -> tuple[str, ...]:
    """从 `parse_echarts_fence` 返回的 `yaml_fence` 文本剥离首尾围栏行以保留外层原缩进与围栏符。"""
    raw_lines = yaml_fence.replace("\r\n", "\n").replace("\r", "\n").strip("\n").splitlines()
    if len(raw_lines) >= 2 and _INNER_FENCE_LINE_RE.match(raw_lines[0]) and _INNER_FENCE_LINE_RE.match(raw_lines[-1]):
        return tuple(raw_lines[1:-1])
    return tuple(raw_lines)


def normalize_chart_artifact_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """对齐 `markdown-kit` 与 `agent-protocol` 的跨生态图表载荷归一化辅助。

    - Mermaid：兼容读取 `option.code`（`markdown-mermaid-py` 返回结构）并补齐 `diagramCode`；
    - ECharts：保留 `echartsTheme` / `theme`、`height`（CSS 长度字符串）与 `aspectRatio`（正数）不被丢弃。
    """
    out: dict[str, Any] = dict(raw)
    chart_type = str(out.get("chartType") or out.get("chart_type") or "").strip().lower()
    opt = out.get("option")
    if isinstance(opt, Mapping):
        opt_dict = dict(opt)
        out["option"] = opt_dict
        if chart_type == "mermaid":
            diag = out.get("diagramCode") if "diagramCode" in out else out.get("diagram_code")
            if not diag and isinstance(opt_dict.get("code"), str) and opt_dict["code"].strip():
                out["diagramCode"] = opt_dict["code"]
            elif isinstance(diag, str) and diag.strip():
                out["diagramCode"] = diag
    if "echartsTheme" not in out and out.get("echarts_theme") is not None:
        out["echartsTheme"] = out["echarts_theme"]
    return out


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
    """识别全零图（含 `stat` 块的 `value` / `items`）：优先直接委托 `markdown_echarts.is_all_zero_option`。"""
    if not isinstance(spec, Mapping):
        return False
    opt = spec.get("option") if isinstance(spec.get("option"), Mapping) else spec
    if not isinstance(opt, Mapping):
        return False
    if "series" in opt or "dataset" in opt or "value" in opt or "items" in opt:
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

    # 兜底支持 stat 块 `value` 与 `items` 列表判定（纯文本非空指标卡不误判为全零图表）
    has_text_stat_value = False
    if not has_data_container and ("value" in opt or "items" in opt):
        if "value" in opt:
            has_data_container = True
            top_v = opt.get("value")
            if isinstance(top_v, str) and top_v.strip():
                has_text_stat_value = True
            else:
                _collect_numeric_points(top_v, numeric_vals)
        items = opt.get("items")
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            has_data_container = True
            for it in items:
                if isinstance(it, Mapping) and "value" in it:
                    iv = it["value"]
                    if isinstance(iv, str) and iv.strip():
                        has_text_stat_value = True
                    else:
                        _collect_numeric_points(iv, numeric_vals)

    if not has_data_container:
        return False
    if not numeric_vals:
        return not has_text_stat_value
    return all(_is_zero_or_null(v) for v in numeric_vals)


def _process_echarts_segment(
    seg: MarkdownSegment,
    *,
    drop_zero_series: bool,
    policy: Literal["comment", "drop", "keep"],
    strict_validate: bool,
) -> tuple[MarkdownSegment | None, bool]:
    """解析、校验并过滤单个 ECharts 围栏；严格模式直接消费 `parse_echarts_fence` 修复返回值。"""
    raw_body = "\n".join(seg.lines)
    parsed: Any = None
    out_seg: MarkdownSegment = seg

    if strict_validate:
        from tidaltolabs.markdown_echarts import EChartsFenceError, parse_echarts_fence

        try:
            spec = parse_echarts_fence(raw_body)
        except EChartsFenceError:
            if policy == "drop":
                return None, False
            if policy == "comment":
                return MarkdownSegment(kind="prose", lines=("<!-- [已拦截不合规 ECharts 图表围栏] -->",)), False
            return seg, False
        parsed = spec
        # 直接消费 parse_echarts_fence 修复并标准化后的 YAML 正文，绝不丢弃重跑裸 yaml.safe_load
        repaired_fence = spec.get("yaml_fence")
        if isinstance(repaired_fence, str) and repaired_fence.strip():
            out_seg = MarkdownSegment(
                kind="fence",
                lines=_strip_outer_fence_lines(repaired_fence),
                fence_open=seg.fence_open,
                fence_close=seg.fence_close,
                fence_indent=seg.fence_indent,
                fence_char=seg.fence_char,
                fence_len=seg.fence_len,
                fence_lang=seg.fence_lang,
            )
    else:
        import yaml

        try:
            parsed = yaml.safe_load(raw_body)
        except yaml.YAMLError:
            parsed = None

        if not isinstance(parsed, Mapping):
            if policy == "drop":
                return None, False
            if policy == "comment":
                return (
                    MarkdownSegment(kind="prose", lines=("<!-- [已拦截不合规 ECharts 围栏：配置语法无效] -->",)),
                    False,
                )
            return seg, False

    if drop_zero_series and _is_zero_series_echarts_spec(parsed):
        if policy == "comment":
            return MarkdownSegment(kind="prose", lines=("<!-- [已过滤全零/空数据 ECharts 图表] -->",)), False
        return None, False

    return out_seg, True


__all__ = [
    "MarkdownSegment",
    "_is_zero_series_echarts_spec",
    "_process_echarts_segment",
    "_process_mermaid_segment",
    "normalize_chart_artifact_payload",
]
