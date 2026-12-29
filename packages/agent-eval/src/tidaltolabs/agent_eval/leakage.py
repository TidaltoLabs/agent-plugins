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


def _compile_marker_pattern(markers: Sequence[str]) -> re.Pattern[str] | None:
    cleaned = sorted({str(m).strip() for m in markers if str(m).strip()}, key=len, reverse=True)
    if not cleaned:
        return None
    joined = "|".join(re.escape(m) for m in cleaned)
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{joined})(?![A-Za-z0-9_])", re.IGNORECASE)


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


def _is_ignored_field(key: str, field_path: str, ignore_set: frozenset[str]) -> bool:
    """精确放行宿主声明的合法业务键（支持键名或完整点分路径，如 `metrics.pass_rate`）。"""
    if not ignore_set:
        return False
    return key in ignore_set or field_path in ignore_set


def _scan_text_line_markers(
    line_text: str,
    *,
    location: str,
    line_no: int,
    pattern: re.Pattern[str],
    ignore_set: frozenset[str],
    findings: list[LeakageFinding],
) -> None:
    """扫描单行文本中的标记词；对形如 `"<ignored>":` 或 `<ignored>:` 的键仅跳过该键词元本身。"""
    for match in pattern.finditer(line_text):
        tok = match.group(0)
        if tok in ignore_set or tok.lower() in {x.lower() for x in ignore_set}:
            # 仅当该词元紧跟键值分隔符（JSON/YAML/赋值）时按合法业务键放行
            after = line_text[match.end() :].lstrip()
            if after.startswith(('":', "':", ":", "=")):
                continue
        findings.append(
            LeakageFinding(
                kind="marker",
                location=location,
                marker=tok.lower(),
                line=line_no,
                offset=match.start(),
                value_len=len(line_text),
            )
        )


def _scan_structured_tree(
    node: Any,
    *,
    location: str,
    field_path: str,
    pattern: re.Pattern[str],
    ignore_set: frozenset[str],
    findings: list[LeakageFinding],
) -> None:
    """递归扫描内存字典/列表结构中的键名与字符串值，严格执行 `ignore_fields` 精确放行。"""
    if isinstance(node, Mapping):
        for raw_key, val in node.items():
            key = str(raw_key)
            next_path = f"{field_path}.{key}" if field_path else key
            if _is_ignored_field(key, next_path, ignore_set):
                continue
            for match in pattern.finditer(key):
                findings.append(
                    LeakageFinding(
                        kind="marker",
                        location=location,
                        marker=match.group(0).lower(),
                        offset=match.start(),
                        field_path=next_path,
                    )
                )
            _scan_structured_tree(
                val,
                location=location,
                field_path=next_path,
                pattern=pattern,
                ignore_set=ignore_set,
                findings=findings,
            )
    elif isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        for idx, item in enumerate(node):
            next_path = f"{field_path}[{idx}]"
            _scan_structured_tree(
                item,
                location=location,
                field_path=next_path,
                pattern=pattern,
                ignore_set=ignore_set,
                findings=findings,
            )
    elif isinstance(node, str):
        for match in pattern.finditer(node):
            findings.append(
                LeakageFinding(
                    kind="marker",
                    location=location,
                    marker=match.group(0).lower(),
                    offset=match.start(),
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
        pattern = _compile_marker_pattern((*base_markers, *extra_markers))
        if pattern is None:
            return
        ignore_set = frozenset(str(f).strip() for f in ignore_fields if str(f).strip())
        findings: list[LeakageFinding] = []

        if isinstance(tree_or_dir, (Mapping, list, tuple)):
            _scan_structured_tree(
                tree_or_dir,
                location="<memory>",
                field_path="",
                pattern=pattern,
                ignore_set=ignore_set,
                findings=findings,
            )
        elif not isinstance(tree_or_dir, (str, Path)):
            _scan_structured_tree(
                list(tree_or_dir),
                location="<memory>",
                field_path="",
                pattern=pattern,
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
                except (OSError, UnicodeDecodeError):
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
                            pattern=pattern,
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
                            pattern=pattern,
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
                                pattern=pattern,
                                ignore_set=ignore_set,
                                findings=findings,
                            )
                        else:
                            _scan_text_line_markers(
                                line_text,
                                location=rel,
                                line_no=line_no,
                                pattern=pattern,
                                ignore_set=ignore_set,
                                findings=findings,
                            )
                    continue

                for line_no, line_text in enumerate(raw_text.splitlines(), start=1):
                    _scan_text_line_markers(
                        line_text,
                        location=rel,
                        line_no=line_no,
                        pattern=pattern,
                        ignore_set=ignore_set,
                        findings=findings,
                    )

        if findings:
            raise LeakageError(findings)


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
]
