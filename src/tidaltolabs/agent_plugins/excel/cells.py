"""电子表格单元格规范化、防公式注入与文件名/Sheet 名安全清洗纯函数。"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

# P0-13：补齐 \n 触发符并结合前置空白剥离识别前导空白隐藏公式注入
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
_LEADING_WS_FOR_FORMULA = " \t\r\n\x0b\x0c\u00a0\u3000\ufeff\u200b"
_FORMULA_TRIGGERS = ("=", "+", "-", "@")
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_NUMERIC_TEXT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_CST_TZ = timezone(timedelta(hours=8))
_DEFAULT_ID_HEADER_KEYWORDS = ("编号", "编码", "工号", "id", "手机", "电话", "身份证", "证件")


def _matches_id_keyword(header: str, keywords: Sequence[str]) -> bool:
    """判断单个表头是否命中标识列关键字（短 ASCII 词按词/下划线/驼峰边界匹配）。"""
    low = header.lower()
    for kw in keywords:
        kw_low = kw.lower()
        if not kw_low:
            continue
        if kw_low.isascii() and len(kw_low) <= 3:
            esc = re.escape(kw_low)
            if re.search(rf"(?:^|[^a-z0-9]){esc}(?:$|[^a-z0-9])", low):
                return True
            camel_pat = rf"[a-z0-9](?:{re.escape(kw_low.capitalize())}|{re.escape(kw_low.upper())})(?:$|[^a-z])"
            if re.search(camel_pat, header):
                return True
        elif kw_low in low:
            return True
    return False


def display_width(text: str) -> int:
    """按全角汉字计 2、ASCII 计 1 估算电子表格列宽。"""
    w = 0
    for ch in text:
        w += 2 if ord(ch) > 127 else 1
    return w


def sanitize_export_filename(title: str, *, fallback: str = "export", max_len: int = 60) -> str:
    """将任意标题清洗为安全的无路径注入导出文件基名。"""
    clean = _UNSAFE_FILENAME_RE.sub("_", str(title or "").strip())
    clean = re.sub(r"_+", "_", clean).strip(" ._")
    if not clean:
        return fallback
    return clean[: max(1, int(max_len))].rstrip(" ._") or fallback


def sanitize_spreadsheet_cell(value: Any) -> Any:
    """对以危险公式触发符（或前导空白/不换行空格/控制符后接触发符）开头的字符串前置单引号。"""
    if isinstance(value, str):
        if value.startswith(_FORMULA_PREFIXES) or value.lstrip(_LEADING_WS_FOR_FORMULA).startswith(_FORMULA_TRIGGERS):
            return f"'{value}"
    return value


def normalize_excel_cell(
    value: Any,
    *,
    id_like: bool = False,
    bool_labels: tuple[str, str] = ("是", "否"),
    escape_formulas: bool = True,
) -> Any:
    """规范化电子表格单元格值：防长数字/前导零丢精、防 NaN/Inf、可选公式前缀安全转义。"""

    def _safe_str(raw: str) -> str:
        return str(sanitize_spreadsheet_cell(raw)) if escape_formulas else raw

    if value is None:
        return ""
    if isinstance(value, bool):
        return bool_labels[0] if value else bool_labels[1]
    if isinstance(value, int):
        if abs(value) > 99_999_999_999 or id_like:
            return _safe_str(str(value))
        return value
    if isinstance(value, float):
        return "" if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, Decimal):
        if value.is_nan() or value.is_infinite():
            return ""
        exp_adj = value.adjusted()
        if exp_adj > 30 or exp_adj < -30:
            return _safe_str(str(value))
        text_dec = format(value, "f")
        digits_only = text_dec.lstrip("-").split(".", 1)[0]
        sig_digits = len(text_dec.lstrip("-").replace(".", "").lstrip("0") or "0")
        if id_like or len(digits_only) > 11 or sig_digits > 15:
            return _safe_str(text_dec)
        if value == value.to_integral_value():
            int_dec = int(value)
            return _safe_str(text_dec) if abs(int_dec) > 99_999_999_999 else int_dec
        float_val = float(value)
        return "" if (math.isnan(float_val) or math.isinf(float_val)) else float_val

    text = str(value)
    stripped = text.strip()
    if not stripped:
        return ""
    if id_like:
        return _safe_str(text)
    if stripped.startswith("0") and len(stripped) > 1 and not stripped.startswith(("0.", "-0.")):
        return _safe_str(text)
    if _NUMERIC_TEXT_RE.match(stripped):
        digits_only = stripped.lstrip("-").split(".", 1)[0]
        if len(digits_only) > 11:
            return _safe_str(text)
        if "." in stripped:
            try:
                num_val = float(stripped)
                return "" if (math.isnan(num_val) or math.isinf(num_val)) else num_val
            except ValueError:
                return _safe_str(text)
        try:
            int_val = int(stripped)
            return _safe_str(text) if abs(int_val) > 99_999_999_999 else int_val
        except ValueError:
            return _safe_str(text)
    return _safe_str(text)


def build_timestamped_export_filename(
    title: str,
    *,
    ext: str = ".xlsx",
    fallback: str = "全量数据导出",
    max_len: int = 60,
    now: datetime | None = None,
) -> str:
    """生成经过路径字符清洗且附带时间戳的导出文件名。"""
    clean = sanitize_export_filename(title, fallback=fallback, max_len=max_len)
    ts = now or datetime.now(_CST_TZ)
    suffix = ext if ext.startswith(".") else f".{ext}"
    return f"{clean}_{ts:%Y%m%d_%H%M%S}{suffix}"


def sanitize_sheet_name(
    name: str,
    *,
    fallback: str = "Sheet",
    used_names: set[str] | None = None,
) -> str:
    """清洗 Excel 工作表名称（剔除非法字符与控制符、限制 31 字符、支持大小写不敏感去重）。"""
    cleaned = re.sub(r"[\x00-\x1f\x7f\\/?*\[\]:]+", "_", str(name or "")).strip("' ")
    if len(cleaned) > 31:
        cleaned = cleaned[:31].rstrip("' ")
    if not cleaned:
        fb = re.sub(r"[\x00-\x1f\x7f\\/?*\[\]:]+", "_", str(fallback or "Sheet")).strip("' ")[:31]
        cleaned = fb or "Sheet"
    if used_names is None:
        return cleaned

    cand = cleaned
    idx = 2
    while cand.lower() in used_names:
        suffix = f"_{idx}"
        head = cleaned[: max(1, 31 - len(suffix))].rstrip("' ")
        cand = f"{head}{suffix}"
        idx += 1
    used_names.add(cand.lower())
    return cand


__all__ = [
    "_CST_TZ",
    "_DEFAULT_ID_HEADER_KEYWORDS",
    "_matches_id_keyword",
    "build_timestamped_export_filename",
    "display_width",
    "normalize_excel_cell",
    "sanitize_export_filename",
    "sanitize_sheet_name",
    "sanitize_spreadsheet_cell",
]
