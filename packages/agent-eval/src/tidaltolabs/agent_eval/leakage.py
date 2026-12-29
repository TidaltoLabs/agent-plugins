"""防泄密绊线（LeakageTripwire）：拦截泄露路径与裁决标记词，脱敏报错绝不回显敏感正文。"""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

DEFAULT_VERDICT_MARKERS: tuple[str, ...] = (
    "expected_answer",
    "expected_answers",
    "rubric",
    "rubrics",
    "deterministic_eval_summary",
    "passed_count",
    "pass_rate",
    "golden_answer",
    "ground_truth",
)

_SKIP_DIR_NAMES = frozenset({".git", "__pycache__", ".venv", "node_modules", ".pytest_cache", ".mypy_cache"})
_SKIP_BINARY_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".xlsx", ".xls", ".zip", ".tar", ".gz", ".whl", ".pyc"}
)


@dataclass(frozen=True)
class LeakageFinding:
    """单条防泄密命中摘要（仅记录位置、偏移与标记名，严禁保存敏感正文）。"""

    kind: Literal["path", "marker"]
    location: str
    marker: str
    line: int | None = None
    offset: int | None = None
    field_path: str | None = None
    value_len: int | None = None

    def format_summary(self) -> str:
        """生成脱敏后的可读摘要字符串。"""
        parts = [f"[{self.kind}] location={self.location}", f"marker={self.marker}"]
        if self.field_path:
            parts.append(f"field={self.field_path}")
        if self.line is not None:
            parts.append(f"line={self.line}")
        if self.offset is not None:
            parts.append(f"offset={self.offset}")
        if self.value_len is not None:
            parts.append(f"redacted_len={self.value_len}")
        return " ".join(parts)


class LeakageError(AssertionError):
    """防泄密绊线触发异常（携带脱敏命中摘要，绝不回显敏感正文）。"""

    def __init__(self, findings: Sequence[LeakageFinding], *, message: str | None = None) -> None:
        self.findings: tuple[LeakageFinding, ...] = tuple(findings)
        summary = "\n".join(f"  - {f.format_summary()}" for f in self.findings[:20])
        more = f"\n  … 另有 {len(self.findings) - 20} 处命中未展开" if len(self.findings) > 20 else ""
        head = message or f"检测到 {len(self.findings)} 处评测防泄密违例（正文已脱敏）："
        super().__init__(f"{head}\n{summary}{more}")


_TOKEN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|[^A-Za-z0-9]|$)|[A-Z]?[a-z]+|\d+")
_CONNECTOR_CHARS = frozenset({"_", "-"})
_CONTAINER_TYPES = (Mapping, list, tuple, set, frozenset)
_NON_IDENT_MARKER_RE = re.compile(r"[^A-Za-z0-9_-]")


def _split_ident_tokens(text: str) -> list[tuple[int, int, str]]:
    """按 camelCase / PascalCase / snake_case / kebab-case 切分标识符词元（保留字符偏移）。"""
    return [(m.start(), m.end(), m.group(0).lower()) for m in _TOKEN_RE.finditer(text)]


@dataclass(frozen=True)
class _CompiledMarkers:
    """编译后的裁决标记匹配器：支持分词归一化序列与非标识符字面量双轨扫描。"""

    token_sequences: tuple[tuple[str, tuple[str, ...]], ...]
    literal_pattern: re.Pattern[str] | None

    def iter_matches(self, text: str) -> list[tuple[str, int, int]]:
        """返回文本中全部命中的 `(规范化标记名, 起始偏移, 结束偏移)` 列表（按偏移升序且去重）。"""
        hits: list[tuple[int, int, str]] = []
        seen_spans: set[tuple[int, int, str]] = set()

        if self.token_sequences:
            tokens = _split_ident_tokens(text)
            n = len(tokens)
            for idx in range(n):
                for raw_marker, seq in self.token_sequences:
                    k = len(seq)
                    if idx + k > n:
                        continue
                    # 连续词元匹配，且相邻词元之间仅允许空串（camelCase）或 `_`/`-` 连接符
                    matched = True
                    for offset in range(k):
                        if tokens[idx + offset][2] != seq[offset]:
                            matched = False
                            break
                        if offset > 0:
                            gap = text[tokens[idx + offset - 1][1] : tokens[idx + offset][0]]
                            if gap and gap not in _CONNECTOR_CHARS:
                                matched = False
                                break
                    if not matched:
                        continue
                    start_pos = tokens[idx][0]
                    end_pos = tokens[idx + k - 1][1]
                    span_key = (start_pos, end_pos, raw_marker)
                    if span_key not in seen_spans:
                        seen_spans.add(span_key)
                        hits.append((start_pos, end_pos, raw_marker))

        if self.literal_pattern is not None:
            for match in self.literal_pattern.finditer(text):
                marker = match.group(0).lower()
                span_key = (match.start(), match.end(), marker)
                if span_key not in seen_spans:
                    seen_spans.add(span_key)
                    hits.append((match.start(), match.end(), marker))

        hits.sort(key=lambda item: (item[0], item[1], item[2]))
        return [(marker, start_pos, end_pos) for start_pos, end_pos, marker in hits]


def _compile_marker_matcher(markers: Sequence[str]) -> _CompiledMarkers | None:
    cleaned = sorted({str(m).strip() for m in markers if str(m).strip()}, key=len, reverse=True)
    if not cleaned:
        return None
    token_seqs: list[tuple[str, tuple[str, ...]]] = []
    literal_markers: list[str] = []
    for raw in cleaned:
        if _NON_IDENT_MARKER_RE.search(raw):
            literal_markers.append(raw)
            continue
        toks = tuple(t for _, _, t in _split_ident_tokens(raw))
        if toks:
            token_seqs.append((raw.lower(), toks))
        else:
            literal_markers.append(raw)
    literal_pattern: re.Pattern[str] | None = None
    if literal_markers:
        joined = "|".join(re.escape(m) for m in literal_markers)
        literal_pattern = re.compile(rf"(?<![A-Za-z0-9_])(?:{joined})(?![A-Za-z0-9_])", re.IGNORECASE)
    if not token_seqs and literal_pattern is None:
        return None
    return _CompiledMarkers(token_sequences=tuple(token_seqs), literal_pattern=literal_pattern)


def _match_glob(rel_posix: str, filename: str, pattern: str) -> bool:
    pat = pattern.strip()
    if not pat:
        return False
    if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(filename, pat):
        return True
    try:
        if PurePosixPath(rel_posix).match(pat):
            return True
    except ValueError:
        return False
    if pat.startswith("**/") and fnmatch.fnmatch(rel_posix, pat[3:]):
        return True
    return False


def _is_ignored_key_for_value(
    key: str,
    field_path: str,
    val: Any,
    ignore_set: frozenset[str],
    *,
    is_container: bool | None = None,
) -> bool:
    """判定键名本身是否可被 `ignore_fields` 豁免（绝不豁免子树扫描）。

    - 含 `.` 的项按精确点分路径 `field_path` 匹配（仍会递归扫描 `val` 子树）；
    - 无 `.` 的项仅在 `val` 为标量（非容器）时豁免键名告警，其字符串值正文仍必须扫描。
    """
    if not ignore_set:
        return False
    # 含 `.` 的精确点分路径仅豁免键名本身（仍会递归扫描 val 子树）
    if "." in field_path and field_path in ignore_set:
        return True
    # 无 `.` 的裸键名无论位于顶层还是嵌套层，均仅在 val 为标量时豁免键名告警
    if "." not in key and key in ignore_set:
        container_flag = isinstance(val, _CONTAINER_TYPES) if is_container is None else is_container
        return not container_flag
    return False


def _is_plain_ignored_line_key(
    tok: str,
    after_text: str,
    plain_ignore_lower: frozenset[str],
) -> bool:
    """纯文本行扫描时仅放行无点分路径的合法标量键名（紧跟键值分隔符且非容器起始）。"""
    if tok.lower() not in plain_ignore_lower:
        return False
    after = after_text.lstrip()
    for sep in ('":', "':", ":", "="):
        if after.startswith(sep):
            val_prefix = after[len(sep) :].lstrip()
            # 值若为容器（对象/数组），绝不豁免键名告警
            if val_prefix.startswith(("{", "[")):
                return False
            return True
    return False


def _scan_text_line_markers(
    line_text: str,
    *,
    location: str,
    line_no: int,
    matcher: _CompiledMarkers,
    ignore_set: frozenset[str],
    findings: list[LeakageFinding],
) -> None:
    """扫描单行文本中的标记词；对形如 `"<ignored>": <scalar>` 的键仅跳过该键词元本身。"""
    plain_ignore_lower = frozenset(x.lower() for x in ignore_set if "." not in x)
    for marker, offset, end_offset in matcher.iter_matches(line_text):
        # 仅当匹配范围精确对应键词元本身（如 `"pass_rate": 0.9`）时检查是否豁免
        if plain_ignore_lower and _is_plain_ignored_line_key(
            line_text[offset:end_offset],
            line_text[end_offset:],
            plain_ignore_lower,
        ):
            continue
        findings.append(
            LeakageFinding(
                kind="marker",
                location=location,
                marker=marker,
                line=line_no,
                offset=offset,
                value_len=len(line_text),
            )
        )


def _scan_structured_tree(
    node: Any,
    *,
    location: str,
    field_path: str,
    matcher: _CompiledMarkers,
    ignore_set: frozenset[str],
    findings: list[LeakageFinding],
) -> None:
    """递归扫描内存字典/列表/集合结构中的键名与字符串值。

    命中 `ignore_fields` 时仅豁免键名本身告警，严禁 `continue` 跳过递归扫描 `val` 子树或字符串值。
    """
    if isinstance(node, Mapping):
        for raw_key, val in node.items():
            key = str(raw_key)
            next_path = f"{field_path}.{key}" if field_path else key
            if not _is_ignored_key_for_value(key, next_path, val, ignore_set):
                for marker, offset, _end_offset in matcher.iter_matches(key):
                    findings.append(
                        LeakageFinding(
                            kind="marker",
                            location=location,
                            marker=marker,
                            offset=offset,
                            field_path=next_path,
                        )
                    )
            # 无论键名是否豁免，始终递归扫描值（含嵌套容器与字符串值正文）
            _scan_structured_tree(
                val,
                location=location,
                field_path=next_path,
                matcher=matcher,
                ignore_set=ignore_set,
                findings=findings,
            )
    elif isinstance(node, (Sequence, set, frozenset)) and not isinstance(node, (str, bytes, bytearray)):
        for idx, item in enumerate(node):
            next_path = f"{field_path}[{idx}]"
            _scan_structured_tree(
                item,
                location=location,
                field_path=next_path,
                matcher=matcher,
                ignore_set=ignore_set,
                findings=findings,
            )
    elif isinstance(node, str):
        for marker, offset, _end_offset in matcher.iter_matches(node):
            findings.append(
                LeakageFinding(
                    kind="marker",
                    location=location,
                    marker=marker,
                    offset=offset,
                    field_path=field_path or "$",
                    value_len=len(node),
                )
            )


def _iter_scannable_files(root: Path) -> list[Path]:
    """遍历目录下可扫描的文本文件（跳过缓存目录与常见二进制产物）。"""
    out: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in _SKIP_DIR_NAMES for part in rel_parts):
            continue
        if path.suffix.lower() in _SKIP_BINARY_SUFFIXES:
            continue
        out.append(path)
    return out


class LeakageTripwire:
    """评测防泄密绊线：防止求解器或演进器访问黄金答案、裁决摘要或禁止路径。"""

    @staticmethod
    def assert_no_leak_paths(root: str | Path, leak_globs: Sequence[str]) -> None:
        """断言 `root` 目录树下不存在匹配 `leak_globs` 的文件或子路径。"""
        base = Path(root)
        if not base.exists():
            raise FileNotFoundError(f"防泄密检查目录不存在：{base}")
        if not leak_globs:
            return

        findings: list[LeakageFinding] = []
        for item in sorted(base.rglob("*")):
            rel_parts = item.relative_to(base).parts
            if any(part in _SKIP_DIR_NAMES for part in rel_parts):
                continue
            rel_posix = item.relative_to(base).as_posix()
            for pat in leak_globs:
                if _match_glob(rel_posix, item.name, pat):
                    findings.append(
                        LeakageFinding(
                            kind="path",
                            location=rel_posix,
                            marker=pat,
                        )
                    )
                    break
        if findings:
            raise LeakageError(findings, message=f"检测到 {len(findings)} 处受禁泄密路径：")

    @staticmethod
    def assert_no_verdict_markers(
        tree_or_dir: str | Path | Mapping[str, Any] | Sequence[Any],
        *,
        extra_markers: Sequence[str] = (),
        ignore_fields: Sequence[str] = (),
        base_markers: Sequence[str] = DEFAULT_VERDICT_MARKERS,
    ) -> None:
        """扫描目录、单文件或内存数据树中的裁决/答案标记词，命中硬抛 `LeakageError`（脱敏）。

        支持宿主通过 `ignore_fields` 仅放行特定合法业务键（如 BI 报表的 `"pass_rate"`），
        不会关闭其余字段或其他标记词扫描。
        """
        matcher = _compile_marker_matcher((*base_markers, *extra_markers))
        if matcher is None:
            return
        ignore_set = frozenset(str(f).strip() for f in ignore_fields if str(f).strip())
        findings: list[LeakageFinding] = []

        if isinstance(tree_or_dir, (Mapping, list, tuple)):
            _scan_structured_tree(
                tree_or_dir,
                location="<memory>",
                field_path="",
                matcher=matcher,
                ignore_set=ignore_set,
                findings=findings,
            )
        elif not isinstance(tree_or_dir, (str, Path)):
            _scan_structured_tree(
                list(tree_or_dir),
                location="<memory>",
                field_path="",
                matcher=matcher,
                ignore_set=ignore_set,
                findings=findings,
            )
        else:
            target = Path(tree_or_dir)
            if not target.exists():
                raise FileNotFoundError(f"防泄密扫描目标不存在：{target}")
            files = [target] if target.is_file() else _iter_scannable_files(target)
            base_dir = target.parent if target.is_file() else target
            for fp in files:
                rel = fp.relative_to(base_dir).as_posix()
                try:
                    raw_text = fp.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    # 非 UTF-8 文件绝不静默跳过：追加不可解码告警并用 latin-1 保留 ASCII 继续扫描
                    try:
                        raw_bytes = fp.read_bytes()
                    except OSError:
                        findings.append(LeakageFinding(kind="path", location=rel, marker="unreadable_file"))
                        continue
                    findings.append(
                        LeakageFinding(
                            kind="marker",
                            location=rel,
                            marker="non_utf8_undecodable",
                            value_len=len(raw_bytes),
                        )
                    )
                    raw_text = raw_bytes.decode("latin-1")
                except OSError:
                    findings.append(LeakageFinding(kind="path", location=rel, marker="unreadable_file"))
                    continue

                suffix = fp.suffix.lower()
                if suffix == ".json":
                    try:
                        doc = json.loads(raw_text)
                    except ValueError:
                        doc = None
                    if isinstance(doc, (Mapping, list)):
                        _scan_structured_tree(
                            doc,
                            location=rel,
                            field_path="",
                            matcher=matcher,
                            ignore_set=ignore_set,
                            findings=findings,
                        )
                        continue
                elif suffix in {".yaml", ".yml"}:
                    try:
                        import yaml

                        doc = yaml.safe_load(raw_text)
                    except Exception:
                        doc = None
                    if isinstance(doc, (Mapping, list)):
                        _scan_structured_tree(
                            doc,
                            location=rel,
                            field_path="",
                            matcher=matcher,
                            ignore_set=ignore_set,
                            findings=findings,
                        )
                        continue
                elif suffix == ".jsonl":
                    for line_no, line_text in enumerate(raw_text.splitlines(), start=1):
                        stripped = line_text.strip()
                        if not stripped:
                            continue
                        try:
                            doc = json.loads(stripped)
                        except ValueError:
                            doc = None
                        if isinstance(doc, (Mapping, list)):
                            _scan_structured_tree(
                                doc,
                                location=f"{rel}:{line_no}",
                                field_path="",
                                matcher=matcher,
                                ignore_set=ignore_set,
                                findings=findings,
                            )
                        else:
                            _scan_text_line_markers(
                                line_text,
                                location=rel,
                                line_no=line_no,
                                matcher=matcher,
                                ignore_set=ignore_set,
                                findings=findings,
                            )
                    continue

                for line_no, line_text in enumerate(raw_text.splitlines(), start=1):
                    _scan_text_line_markers(
                        line_text,
                        location=rel,
                        line_no=line_no,
                        matcher=matcher,
                        ignore_set=ignore_set,
                        findings=findings,
                    )

        if findings:
            raise LeakageError(findings)


def _merge_spans(matches: list[tuple[str, int, int]]) -> list[tuple[int, int]]:
    """合并重叠字符区间（保留最长覆盖范围，避免短词截断长词）。"""
    if not matches:
        return []
    spans = sorted(((start, end) for _, start, end in matches), key=lambda item: (item[0], -item[1]))
    merged: list[tuple[int, int]] = [spans[0]]
    for start, end in spans[1:]:
        prev_start, prev_end = merged[-1]
        if start < prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def sanitize_verdict_markers(
    text: str,
    markers: Sequence[str] = DEFAULT_VERDICT_MARKERS,
    *,
    replacement: str = "[verdict_term]",
) -> str:
    """将文本中的裁决标记词中性替换为占位符，语义与 `LeakageTripwire` 完全对齐。

    说明:
        - 复用 `_compile_marker_matcher`（支持 snake_case / kebab-case / camelCase /
          PascalCase 大小写不敏感分词匹配与非标识符字面量匹配），避免短词截断长词；
        - 不误伤不含词元边界的普通英文单词（如 `unrubricated`）；
        - 替换前校验 `replacement` 本身不命中待清洗标记词，保证结果幂等且清洗后
          `LeakageTripwire.assert_no_verdict_markers` 零命中。
    """
    matcher = _compile_marker_matcher(markers)
    if matcher is None:
        return text
    if matcher.iter_matches(replacement):
        raise ValueError(f"replacement 不得命中待清洗的裁决标记词：{replacement!r}")
    if not text:
        return text
    merged = _merge_spans(matcher.iter_matches(text))
    if not merged:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def assert_no_leak_paths(root: str | Path, leak_globs: Sequence[str]) -> None:
    """`LeakageTripwire.assert_no_leak_paths` 的便捷顶层函数入口。"""
    LeakageTripwire.assert_no_leak_paths(root, leak_globs)


def assert_no_verdict_markers(
    tree_or_dir: str | Path | Mapping[str, Any] | Sequence[Any],
    *,
    extra_markers: Sequence[str] = (),
    ignore_fields: Sequence[str] = (),
    base_markers: Sequence[str] = DEFAULT_VERDICT_MARKERS,
) -> None:
    """`LeakageTripwire.assert_no_verdict_markers` 的便捷顶层函数入口。"""
    LeakageTripwire.assert_no_verdict_markers(
        tree_or_dir,
        extra_markers=extra_markers,
        ignore_fields=ignore_fields,
        base_markers=base_markers,
    )


__all__ = [
    "DEFAULT_VERDICT_MARKERS",
    "LeakageError",
    "LeakageFinding",
    "LeakageTripwire",
    "assert_no_leak_paths",
    "assert_no_verdict_markers",
    "sanitize_verdict_markers",
]
