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


class KernelBoundaryGuard:
    """纯标准库 AST 内核边界扫描器：确保内核源码中不存在已注册业务工具名字面量。"""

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
        """扫描目标内核目录下所有 `.py` 模块（自动忽略 docstring 与显式排除文件）。"""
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
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if id(node) in doc_ids:
                        continue
                    lit = node.value
                    if lit in self._tool_names and (rel, lit) not in self._allowed:
                        violations.append(
                            BoundaryViolation(
                                module=rel,
                                line=int(getattr(node, "lineno", 0)),
                                literal=lit,
                                rule="kernel_leak",
                            )
                        )

        return BoundaryAuditReport(
            violations=tuple(violations),
            scanned_files=scanned,
            tool_names_count=len(self._tool_names),
        )
