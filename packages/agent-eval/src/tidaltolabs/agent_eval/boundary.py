"""AST 内核零业务工具名边界守卫：防止核心编排目录出现硬编码业务能力字面量。"""

from __future__ import annotations

import ast
import fnmatch
import pathlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

_SIDE_TABLE_CALL_NAMES = frozenset({"frozenset", "set", "tuple", "list", "dict", "MappingProxyType"})


@dataclass(frozen=True)
class BoundaryViolation:
    """单条边界违例记录。"""

    module: str
    line: int
    literal: str
    rule: Literal["kernel_leak", "side_table", "prompt_leak"]


@dataclass(frozen=True)
class BoundaryAuditReport:
    """AST 内核零业务名扫描报告。"""

    violations: tuple[BoundaryViolation, ...]
    scanned_files: int
    tool_names_count: int

    @property
    def ok(self) -> bool:
        """零违例时返回 `True`。"""
        return len(self.violations) == 0


def _collect_docstring_nodes(tree: ast.AST) -> set[int]:
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                doc_ids.add(id(first.value))
    return doc_ids


def _eval_static_str(node: ast.AST) -> str | None:
    """静态归约常量字符串、常量 `+` 拼接与无插值 f-string 片段。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_static_str(node.left)
        right = _eval_static_str(node.right)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            elif isinstance(val, ast.FormattedValue):
                inner = _eval_static_str(val.value)
                if inner is None:
                    return None
                parts.append(inner)
            else:
                return None
        return "".join(parts)
    return None


def _is_side_table_expr(expr: ast.AST) -> bool:
    if isinstance(expr, (ast.Dict, ast.List, ast.Set, ast.Tuple)):
        return True
    if isinstance(expr, ast.Call):
        func_name = ""
        if isinstance(expr.func, ast.Name):
            func_name = expr.func.id
        elif isinstance(expr.func, ast.Attribute):
            func_name = expr.func.attr
        if func_name in _SIDE_TABLE_CALL_NAMES:
            return True
    return False


def _collect_side_table_nodes(tree: ast.Module) -> set[int]:
    """收集模块顶层容器赋值（含 `frozenset`/`set`/`tuple`/`MappingProxyType`）内部常量节点。"""
    side_ids: set[int] = set()
    for stmt in tree.body:
        val_node: ast.AST | None = None
        if isinstance(stmt, ast.Assign) and _is_side_table_expr(stmt.value):
            val_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None and _is_side_table_expr(stmt.value):
            val_node = stmt.value
        if val_node is not None:
            for sub in ast.walk(val_node):
                if isinstance(sub, (ast.Constant, ast.BinOp, ast.JoinedStr)):
                    side_ids.add(id(sub))
    return side_ids


class KernelBoundaryGuard:
    """纯标准库 AST 内核边界扫描器：确保内核源码中不存在已注册业务工具名字面量与静态旁表。"""

    def __init__(
        self,
        tool_names: Iterable[str],
        *,
        allowed_exceptions: Mapping[tuple[str, str], str] | None = None,
        non_kernel_files: Sequence[str] = ("__init__.py",),
        exclude_globs: Sequence[str] = (),
        check_substring_in_prompts: bool = False,
    ) -> None:
        self._tool_names = frozenset(str(n).strip() for n in tool_names if str(n).strip())
        self._allowed = set((allowed_exceptions or {}).keys())
        self._non_kernel = frozenset(non_kernel_files)
        self._exclude_globs = tuple(str(g) for g in exclude_globs if str(g))
        self._check_substring = bool(check_substring_in_prompts)
        self._substring_pattern: re.Pattern[str] | None = None
        if self._check_substring and self._tool_names:
            ordered = sorted(self._tool_names, key=len, reverse=True)
            joined = "|".join(re.escape(name) for name in ordered)
            self._substring_pattern = re.compile(rf"(?<![A-Za-z0-9_])(?:{joined})(?![A-Za-z0-9_])")

    def _is_excluded(self, rel: str, filename: str) -> bool:
        if rel in self._non_kernel or filename in self._non_kernel:
            return True
        return any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(filename, pat) for pat in self._exclude_globs)

    def scan_directory(self, kernel_dir: pathlib.Path | str) -> BoundaryAuditReport:
        """扫描目标内核目录下所有 `.py` 模块（检测直接常量、静态拼接/f-string、顶层旁表与可选 Prompt 嵌入）。"""
        root = pathlib.Path(kernel_dir)
        if not root.is_dir():
            return BoundaryAuditReport(violations=(), scanned_files=0, tool_names_count=len(self._tool_names))

        violations: list[BoundaryViolation] = []
        scanned = 0
        for py_path in sorted(root.rglob("*.py")):
            rel = py_path.relative_to(root).as_posix()
            if self._is_excluded(rel, py_path.name):
                continue
            scanned += 1
            source = py_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
            doc_ids = _collect_docstring_nodes(tree)
            side_ids = _collect_side_table_nodes(tree)
            # 若 BinOp/JoinedStr 已作为整体命中，仅屏蔽其非精确命中的子表达式
            # 避免精确 tool_name 被降级吞为 prompt_leak
            compound_child_ids: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.BinOp, ast.JoinedStr)):
                    reduced = _eval_static_str(node)
                    if reduced is None:
                        continue
                    is_exact = reduced in self._tool_names
                    is_sub = self._substring_pattern is not None and bool(self._substring_pattern.search(reduced))
                    if is_exact or is_sub:
                        for sub in ast.walk(node):
                            if sub is node:
                                continue
                            # 若外层仅是子串命中，但内层子节点自身就是精确工具名常量，则保留内层按 kernel_leak 报错
                            if not is_exact and isinstance(sub, (ast.Constant, ast.BinOp, ast.JoinedStr)):
                                sub_val = _eval_static_str(sub)
                                if sub_val is not None and sub_val in self._tool_names:
                                    continue
                            compound_child_ids.add(id(sub))

            for node in ast.walk(tree):
                if id(node) in doc_ids or id(node) in compound_child_ids:
                    continue
                if isinstance(node, (ast.Constant, ast.BinOp, ast.JoinedStr)):
                    lit = _eval_static_str(node)
                    if lit is None:
                        continue
                    if lit in self._tool_names:
                        if (rel, lit) not in self._allowed:
                            rule: Literal["kernel_leak", "side_table", "prompt_leak"] = (
                                "side_table" if id(node) in side_ids else "kernel_leak"
                            )
                            violations.append(
                                BoundaryViolation(
                                    module=rel,
                                    line=int(getattr(node, "lineno", 0)),
                                    literal=lit,
                                    rule=rule,
                                )
                            )
                    elif self._substring_pattern is not None and len(lit) > 2:
                        seen_hits: set[str] = set()
                        for match in self._substring_pattern.finditer(lit):
                            tok = match.group(0)
                            if tok in seen_hits or (rel, tok) in self._allowed:
                                continue
                            seen_hits.add(tok)
                            violations.append(
                                BoundaryViolation(
                                    module=rel,
                                    line=int(getattr(node, "lineno", 0)),
                                    literal=tok,
                                    rule="prompt_leak",
                                )
                            )

        # 若同一文件同一行对同一 token 已报精确规则（kernel_leak/side_table），去除重复 prompt_leak
        exact_hits = {
            (v.module, v.line, v.literal)
            for v in violations
            if v.rule in {"kernel_leak", "side_table"}
        }
        deduped = [
            v
            for v in violations
            if not (v.rule == "prompt_leak" and (v.module, v.line, v.literal) in exact_hits)
        ]

        return BoundaryAuditReport(
            violations=tuple(deduped),
            scanned_files=scanned,
            tool_names_count=len(self._tool_names),
        )
