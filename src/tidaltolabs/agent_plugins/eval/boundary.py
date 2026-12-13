"""AST 内核零业务工具名边界守卫：防止核心编排目录出现硬编码业务能力字面量。"""

from __future__ import annotations

import ast
import pathlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class BoundaryViolation:
    """单条边界违例记录。"""

    module: str
    line: int
    literal: str
    rule: Literal["kernel_leak", "side_table"]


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


def _collect_side_table_nodes(tree: ast.Module) -> set[int]:
    """收集模块顶层容器赋值（side table）内部常量节点，用于区分归类。"""
    side_ids: set[int] = set()
    for stmt in tree.body:
        val_node: ast.AST | None = None
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, (ast.Dict, ast.List, ast.Set, ast.Tuple)):
            val_node = stmt.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and stmt.value is not None
            and isinstance(stmt.value, (ast.Dict, ast.List, ast.Set, ast.Tuple))
        ):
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
    ) -> None:
        self._tool_names = frozenset(str(n).strip() for n in tool_names if str(n).strip())
        self._allowed = set((allowed_exceptions or {}).keys())
        self._non_kernel = frozenset(non_kernel_files)

    def scan_directory(self, kernel_dir: pathlib.Path | str) -> BoundaryAuditReport:
        """扫描目标内核目录下所有 `.py` 模块（检测直接常量、静态拼接/f-string 与顶层旁表）。"""
        root = pathlib.Path(kernel_dir)
        if not root.is_dir():
            return BoundaryAuditReport(violations=(), scanned_files=0, tool_names_count=len(self._tool_names))

        violations: list[BoundaryViolation] = []
        scanned = 0
        for py_path in sorted(root.rglob("*.py")):
            rel = py_path.relative_to(root).as_posix()
            if rel in self._non_kernel or py_path.name in self._non_kernel:
                continue
            scanned += 1
            source = py_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
            doc_ids = _collect_docstring_nodes(tree)
            side_ids = _collect_side_table_nodes(tree)
            # 若 BinOp/JoinedStr 已作为整体命中，跳过其子 Constant 重复报告
            compound_child_ids: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.BinOp, ast.JoinedStr)):
                    reduced = _eval_static_str(node)
                    if reduced is not None and reduced in self._tool_names:
                        for sub in ast.walk(node):
                            if sub is not node:
                                compound_child_ids.add(id(sub))

            for node in ast.walk(tree):
                if id(node) in doc_ids or id(node) in compound_child_ids:
                    continue
                if isinstance(node, (ast.Constant, ast.BinOp, ast.JoinedStr)):
                    lit = _eval_static_str(node)
                    if lit is not None and lit in self._tool_names and (rel, lit) not in self._allowed:
                        rule: Literal["kernel_leak", "side_table"] = (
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

        return BoundaryAuditReport(
            violations=tuple(violations),
            scanned_files=scanned,
            tool_names_count=len(self._tool_names),
        )
