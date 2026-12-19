"""Markdown 占位符一致性体检器（兼容 Mermaid `option.code` 与 `diagramCode`）。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})([^\r\n]*)$")
_CHART_PLACEHOLDER_RE = re.compile(r"\[\[chart:([^\]\s]+)\]\]")


def _split_markdown_outside_fences(text: str) -> tuple[list[str], bool, int, int, str]:
    """线性扫描 Markdown 围栏，返回 `(围栏外文本行, 是否存在未闭合围栏, echarts数, mermaid数, 最后未闭合语言)`。"""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    in_fence = False
    f_char = ""
    f_len = 0
    f_lang = ""
    echarts_cnt = 0
    mermaid_cnt = 0
    outside_lines: list[str] = []
    for ln in lines:
        if not in_fence:
            m = _FENCE_OPEN_RE.match(ln)
            if m is not None and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                in_fence = True
                f_char = m.group(1)[0]
                f_len = len(m.group(1))
                f_lang = m.group(2).strip().split()[0].lower() if m.group(2).strip() else ""
                if f_lang == "echarts":
                    echarts_cnt += 1
                elif f_lang == "mermaid":
                    mermaid_cnt += 1
                continue
            outside_lines.append(ln)
        else:
            st = ln.lstrip(" ")
            ld = len(ln) - len(st)
            tail = st.rstrip(" \t")
            if ld <= 3 and len(tail) >= f_len and all(c == f_char for c in tail):
                in_fence = False
    return outside_lines, in_fence, echarts_cnt, mermaid_cnt, (f_lang or f_char)


def _has_dataset_source(opt: Mapping[str, Any]) -> bool:
    ds = opt.get("dataset")
    items = ds if isinstance(ds, Sequence) and not isinstance(ds, (str, bytes)) else [ds]
    for entry in items:
        if not isinstance(entry, Mapping):
            continue
        src = entry.get("source")
        if isinstance(src, Sequence) and not isinstance(src, (str, bytes)) and len(src) > 0:
            return True
        if isinstance(src, Mapping) and len(src) > 0:
            return True
    return False


def _is_empty_chart_option(chart: Mapping[str, Any]) -> bool:
    """判断图表配置是否为空（Mermaid 兼容 `diagramCode` / `diagram_code` / `option.code`）。"""
    chart_type = str(chart.get("chartType") or chart.get("chart_type") or "echarts").strip().lower()
    opt = chart.get("option")
    if chart_type == "mermaid":
        if chart.get("diagramCode") or chart.get("diagram_code"):
            return False
        if isinstance(opt, Mapping) and isinstance(opt.get("code"), str) and opt["code"].strip():
            return False
    if not isinstance(opt, Mapping) or not opt:
        return True
    if "series" in opt:
        series = opt.get("series")
        if isinstance(series, Mapping):
            series_list: Sequence[Any] = [series]
        elif isinstance(series, Sequence) and not isinstance(series, (str, bytes)):
            series_list = series
        else:
            return True
        if not series_list:
            return True
        has_non_empty = _has_dataset_source(opt)
        if not has_non_empty:
            for item in series_list:
                if not isinstance(item, Mapping):
                    continue
                data = item.get("data")
                nodes = item.get("nodes")
                links = item.get("links")
                if (
                    (isinstance(data, Sequence) and not isinstance(data, (str, bytes)) and len(data) > 0)
                    or (isinstance(nodes, Sequence) and not isinstance(nodes, (str, bytes)) and len(nodes) > 0)
                    or (isinstance(links, Sequence) and not isinstance(links, (str, bytes)) and len(links) > 0)
                ):
                    has_non_empty = True
                    break
        if not has_non_empty:
            return True
    return False


class ChartPlaceholderValidator:
    """校验 Markdown 正文中 `[[chart:<chart_id>]]` 占位符与产出 `charts` 元数据的一致性。"""

    def __init__(
        self,
        *,
        require_all_charts_referenced: bool = False,
        forbid_duplicate_placeholders: bool = True,
        check_non_empty_series: bool = True,
    ) -> None:
        self._require_all = bool(require_all_charts_referenced)
        self._forbid_duplicates = bool(forbid_duplicate_placeholders)
        self._check_non_empty_series = bool(check_non_empty_series)

    def validate(
        self,
        markdown: str,
        charts: Sequence[Mapping[str, Any]] = (),
    ) -> Any:
        """执行围栏外占位符提取、悬空/重复/未引用/空序列四项校验并返回体检报告。"""
        from tidaltolabs.agent_eval.artifacts import ArtifactValidationIssue, ArtifactValidationReport

        outside_lines, _, _, _, _ = _split_markdown_outside_fences(markdown or "")
        placeholders = _CHART_PLACEHOLDER_RE.findall("\n".join(outside_lines))

        seen: set[str] = set()
        duplicate_ids: list[str] = []
        unique_placeholders: list[str] = []
        for pid in placeholders:
            if pid in seen:
                if pid not in duplicate_ids:
                    duplicate_ids.append(pid)
            else:
                seen.add(pid)
                unique_placeholders.append(pid)

        chart_map: dict[str, Mapping[str, Any]] = {}
        for ch in charts:
            cid = str(ch.get("chartId") or ch.get("chart_id") or "").strip()
            if cid:
                chart_map[cid] = ch

        issues: list[ArtifactValidationIssue] = []
        if self._forbid_duplicates and duplicate_ids:
            for dup_id in duplicate_ids:
                issues.append(
                    ArtifactValidationIssue(
                        "error",
                        "CHART_PLACEHOLDER_DUPLICATE",
                        f"图表占位符 [[chart:{dup_id}]] 重复出现",
                    )
                )

        dangling_ids = [pid for pid in unique_placeholders if pid not in chart_map]
        for d_id in dangling_ids:
            issues.append(
                ArtifactValidationIssue(
                    "error",
                    "CHART_PLACEHOLDER_DANGLING",
                    f"图表占位符 [[chart:{d_id}]] 未匹配到任何产出的图表元数据",
                )
            )

        unreferenced_ids = [cid for cid in chart_map if cid not in seen]
        if self._require_all:
            for u_id in unreferenced_ids:
                issues.append(
                    ArtifactValidationIssue(
                        "error",
                        "CHART_UNREFERENCED",
                        f"图表 {u_id!r} 未在 Markdown 正文占位符中引用",
                    )
                )

        empty_series_ids: list[str] = []
        if self._check_non_empty_series:
            for cid, ch in chart_map.items():
                if _is_empty_chart_option(ch):
                    empty_series_ids.append(cid)
                    issues.append(
                        ArtifactValidationIssue(
                            "error",
                            "CHART_EMPTY_SERIES",
                            f"图表 {cid!r} 的 option 或系列数据为空",
                        )
                    )

        valid = not any(it.severity == "error" for it in issues)
        return ArtifactValidationReport(
            valid=valid,
            artifact_type="chart_placeholders",
            issues=tuple(issues),
            metrics={
                "placeholderCount": len(placeholders),
                "uniquePlaceholderCount": len(unique_placeholders),
                "chartCount": len(chart_map),
                "danglingIds": dangling_ids,
                "duplicateIds": duplicate_ids,
                "unreferencedIds": unreferenced_ids,
                "emptySeriesIds": empty_series_ids,
            },
        )


__all__ = [
    "ChartPlaceholderValidator",
    "_is_empty_chart_option",
    "_split_markdown_outside_fences",
]
