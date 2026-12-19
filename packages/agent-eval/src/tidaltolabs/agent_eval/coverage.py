"""工具与分支决策覆盖门禁：强/弱正向引用扫描、三纪律棘轮豁免表与可选 AST 分支提取。"""

from __future__ import annotations

import ast
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from tidaltolabs.agent_core import AgentContext, ModeSpec, ToolRegistry, ToolSpec

POSITIVE_TOOL_LIST_KEYS: tuple[str, ...] = (
    "tools_include",
    "tools_any",
    "confirm_any",
    "tool_sequence",
    "tool_sequence_prefix",
)
WEAK_TOOL_LIST_KEYS: frozenset[str] = frozenset({"tools_any", "confirm_any"})


@dataclass(frozen=True)
class CoverageExemption:
    """一条工具或分支覆盖豁免记录（`kind='layer_a'` 指向确定性测试，`kind='pending'` 指向待办追踪项）。"""

    kind: Literal["layer_a", "pending"]
    reason: str
    ref: str
    needles: tuple[str, ...] = ()


@dataclass(frozen=True)
class CoverageReport:
    """覆盖门禁执行报告。"""

    passed: bool
    tool_count: int
    branch_count: int
    case_count: int
    uncovered_tools: tuple[str, ...]
    weak_only_tools: tuple[str, ...]
    uncovered_branches: tuple[str, ...]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    def to_markdown(self) -> str:
        """渲染人类与 CI 可读的覆盖门禁诊断报告。"""
        status = "✅ 通过" if self.passed else "❌ 未通过"
        lines = [
            f"# 评测覆盖门禁报告（{status}）",
            "",
            (
                f"- 纳管工具数：**{self.tool_count}** ｜ "
                f"纳管分支点数：**{self.branch_count}** ｜ "
                f"计入用例数：**{self.case_count}**"
            ),
        ]
        if self.uncovered_tools:
            lines.append(f"- 未覆盖工具（{len(self.uncovered_tools)}）：{', '.join(self.uncovered_tools)}")
        if self.weak_only_tools:
            lines.append(f"- 仅弱引用工具（{len(self.weak_only_tools)}）：{', '.join(self.weak_only_tools)}")
        if self.uncovered_branches:
            lines.append(f"- 未覆盖分支（{len(self.uncovered_branches)}）：{', '.join(self.uncovered_branches)}")
        if self.errors:
            lines.extend(["", "## 门禁失败项", ""])
            lines.extend(f"- {err}" for err in self.errors)
        if self.warnings:
            lines.extend(["", "## 告警项", ""])
            lines.extend(f"- {warn}" for warn in self.warnings)
        return "\n".join(lines)


def _walk_expect_references(
    expect: Any,
    tools: dict[str, set[str]],
    strong_tools: set[str],
    branches: dict[str, set[str]],
    case_id: str,
    *,
    in_any_of: bool = False,
) -> None:
    if not isinstance(expect, Mapping):
        return

    def _add_tool(name: str, *, strong: bool) -> None:
        tools.setdefault(name, set()).add(case_id)
        if strong and not in_any_of:
            strong_tools.add(name)

    for key in POSITIVE_TOOL_LIST_KEYS:
        for name in expect.get(key) or ():
            if isinstance(name, str) and name:
                _add_tool(name, strong=(key not in WEAK_TOOL_LIST_KEYS))

    confirm_tool = expect.get("confirm")
    if isinstance(confirm_tool, str) and confirm_tool:
        _add_tool(confirm_tool, strong=True)

    args_map = expect.get("args")
    if isinstance(args_map, Mapping):
        for name in args_map:
            if isinstance(name, str) and name:
                _add_tool(name, strong=True)

    for item in expect.get("branch_took") or ():
        if isinstance(item, Mapping) and isinstance(item.get("at"), str) and item["at"]:
            branches.setdefault(item["at"], set()).add(case_id)

    for sub in expect.get("any_of") or ():
        _walk_expect_references(
            sub,
            tools,
            strong_tools,
            branches,
            case_id,
            in_any_of=True,
        )


def extract_case_references(
    cases: Sequence[Mapping[str, Any]],
    *,
    counted_suites: Collection[str] | None = ("core",),
    counted_worlds: Collection[str] | None = ("fixture", "any"),
) -> tuple[dict[str, set[str]], set[str], dict[str, set[str]], int]:
    """扫描用例集合中所有正向工具引用（排除 `tools_forbid`）、强引用工具集、分支点引用与有效用例数。"""
    tools: dict[str, set[str]] = {}
    strong_tools: set[str] = set()
    branches: dict[str, set[str]] = {}
    total_cases = 0

    for case in cases:
        suite = str(case.get("suite") or "core")
        world = str(case.get("world") or "fixture")
        if counted_suites is not None and suite not in counted_suites:
            continue
        if counted_worlds is not None and world not in counted_worlds:
            continue

        total_cases += 1
        cid = str(case.get("id") or f"case_{total_cases}")
        for turn in case.get("turns") or ():
            if isinstance(turn, Mapping):
                _walk_expect_references(turn.get("expect"), tools, strong_tools, branches, cid)

    return tools, strong_tools, branches, total_cases


def load_cases_from_yaml_dir(cases_dir: Path) -> list[dict[str, Any]]:
    """按需加载 YAML 目录下的评测用例集（支持文件级与用例级 `suite`/`world` 继承）。"""
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError(
            "读取 YAML 评测用例需要 PyYAML（`pyyaml` 是 `tidaltolabs-agent-eval` 的必选依赖，请检查环境安装是否完整）"
        ) from exc

    cases: list[dict[str, Any]] = []
    for path in sorted(cases_dir.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, Mapping):
            continue
        default_suite = raw.get("suite", "core")
        default_world = raw.get("world", "fixture")
        for case in raw.get("cases") or ():
            if isinstance(case, Mapping):
                merged = dict(case)
                merged.setdefault("suite", default_suite)
                merged.setdefault("world", default_world)
                cases.append(merged)
    return cases


def _extract_branch_name(node: ast.Call, *, arg_index: int | None) -> str | None:
    if arg_index is not None:
        if 0 <= arg_index < len(node.args):
            arg = node.args[arg_index]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                return arg.value
        return None

    # 优先读取具名参数 at / name，避免位置参数 run_id 字符串抢占
    for kw in node.keywords:
        if kw.arg in ("at", "name") and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return kw.value.value

    # 三参签名为 branch(run_id, at, took)，分支名固定在第 2 个位置参数
    if len(node.args) >= 3:
        arg1 = node.args[1]
        if isinstance(arg1, ast.Constant) and isinstance(arg1.value, str):
            return arg1.value
        return None

    for idx in (0, 1):
        if idx < len(node.args):
            arg = node.args[idx]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                return arg.value
    return None


def scan_branch_calls_ast(
    root_dir: Path,
    *,
    object_name: str | Collection[str] = "trace",
    method_name: str = "branch",
    arg_index: int | None = None,
) -> tuple[dict[str, list[str]], list[str]]:
    """通用 AST 静态扫描 `<object_name>.<method_name>` 或 `self.<object_name>.<method_name>` 分支决策点。

    `object_name` 兼容单个对象名字符串与多名称集合（如 `("trace", "collector")`）。
    """
    target_names = (
        frozenset({object_name})
        if isinstance(object_name, str)
        else frozenset(str(name) for name in object_name if name)
    )
    found: dict[str, list[str]] = {}
    dynamic: list[str] = []

    for path in sorted(root_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(root_dir).as_posix()
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == method_name
            ):
                continue
            target = node.func.value
            matches_target = (isinstance(target, ast.Name) and target.id in target_names) or (
                isinstance(target, ast.Attribute) and target.attr in target_names
            )
            if matches_target:
                where = f"{rel}:{node.lineno}"
                branch_name = _extract_branch_name(node, arg_index=arg_index)
                if branch_name:
                    found.setdefault(branch_name, []).append(where)
                else:
                    dynamic.append(where)
    return found, dynamic


def _verify_exemptions(
    *,
    label: str,
    registered: set[str],
    referenced: set[str],
    exemptions: Mapping[str, CoverageExemption],
    root_dir: Path | None,
    backlog_path: Path | None,
) -> list[str]:
    errors: list[str] = []
    backlog_text: str | None = None
    if backlog_path is not None and backlog_path.exists():
        backlog_text = backlog_path.read_text(encoding="utf-8")

    for name, ex in sorted(exemptions.items()):
        # 纪律 3：不留僵尸条目
        if name not in registered:
            errors.append(f"僵尸豁免（{label}）：{name!r} 已不在已注册集合中，请清理")
            continue
        # 纪律 2：只减不增棘轮（已被正向引用却仍留在豁免表）
        if name in referenced:
            errors.append(f"过期豁免（{label}）：{name!r} 已有正向评测用例引用，请从豁免表删除")
            continue
        # 纪律 1：依据可核验
        if ex.kind == "layer_a":
            if root_dir is None:
                errors.append(f"豁免校验失败（{label}）：{name!r} 使用了 layer_a 豁免但未传入 root_dir")
                continue
            target_file = root_dir / ex.ref
            if not target_file.exists():
                errors.append(f"无效 layer_a 豁免（{label}）：{name!r} 指向的文件不存在 ({ex.ref})")
                continue
            content = target_file.read_text(encoding="utf-8")
            needles = ex.needles or (name,)
            missing = [needle for needle in needles if needle not in content]
            if missing:
                errors.append(f"layer_a 豁免依据不足（{label}）：{name!r} 在 {ex.ref} 中缺少字面量 {missing}")
        elif ex.kind == "pending":
            if backlog_text is None:
                errors.append(f"豁免校验失败（{label}）：{name!r} 使用了 pending 豁免但未提供有效 backlog_path")
                continue
            if ex.ref not in backlog_text:
                errors.append(f"无效 pending 豁免（{label}）：{name!r} 指向的编号 {ex.ref!r} 不在待办清单中")
        else:
            errors.append(f"未知豁免类型（{label}）：{name!r} kind={ex.kind!r}")
    return errors


class CoverageGuard:
    """工具与分支决策覆盖率机械门禁（强/弱引用区分 + 三纪律棘轮豁免校验）。"""

    @staticmethod
    def registered_tools_from_registry(
        registry: ToolRegistry,
        *,
        mode: ModeSpec | None = None,
        ctx: AgentContext | None = None,
        exclude_meta: bool = True,
    ) -> set[str]:
        """从 `agent-core` `ToolRegistry` 提取待纳入覆盖门禁的工具名集合。"""
        specs: Sequence[ToolSpec]
        if mode is not None and ctx is not None:
            specs = registry.list_tools(mode, ctx)
        else:
            specs = registry.list_all_specs()
        names: set[str] = set()
        for spec in specs:
            if exclude_meta and spec.is_hidden_in_ui:
                continue
            names.add(spec.name)
        return names

    def evaluate(
        self,
        *,
        registered_tools: Collection[str],
        cases: Sequence[Mapping[str, Any]],
        registered_branches: Collection[str] = (),
        exempt_tools: Mapping[str, CoverageExemption] | None = None,
        exempt_branches: Mapping[str, CoverageExemption] | None = None,
        root_dir: Path | None = None,
        backlog_path: Path | None = None,
        counted_suites: Collection[str] | None = ("core",),
        counted_worlds: Collection[str] | None = ("fixture", "any"),
        min_tools: int = 0,
        min_branches: int = 0,
        min_cases: int = 0,
        fail_on_weak_only: bool = False,
    ) -> CoverageReport:
        """执行完整覆盖率校验与豁免纪律审计并返回结构化报告。"""
        reg_tools = set(registered_tools)
        reg_branches = set(registered_branches)
        ex_tools = dict(exempt_tools or {})
        ex_branches = dict(exempt_branches or {})

        tool_refs, strong_tools, branch_refs, case_count = extract_case_references(
            cases,
            counted_suites=counted_suites,
            counted_worlds=counted_worlds,
        )

        errors: list[str] = []
        warnings: list[str] = []

        if len(reg_tools) < min_tools:
            errors.append(f"扫描工具数 {len(reg_tools)} 低于门禁下限 {min_tools}")
        if len(reg_branches) < min_branches:
            errors.append(f"扫描分支数 {len(reg_branches)} 低于门禁下限 {min_branches}")
        if case_count < min_cases:
            errors.append(f"有效计入用例数 {case_count} 低于门禁下限 {min_cases}")

        ref_tool_names = set(tool_refs)
        ref_branch_names = set(branch_refs)

        errors.extend(
            _verify_exemptions(
                label="tool",
                registered=reg_tools,
                referenced=ref_tool_names,
                exemptions=ex_tools,
                root_dir=root_dir,
                backlog_path=backlog_path,
            )
        )
        errors.extend(
            _verify_exemptions(
                label="branch",
                registered=reg_branches,
                referenced=ref_branch_names,
                exemptions=ex_branches,
                root_dir=root_dir,
                backlog_path=backlog_path,
            )
        )

        uncovered_tools = tuple(sorted(reg_tools - ref_tool_names - set(ex_tools)))
        if uncovered_tools:
            errors.append(f"存在未覆盖工具（且未合法豁免）：{list(uncovered_tools)}")

        uncovered_branches = tuple(sorted(reg_branches - ref_branch_names - set(ex_branches)))
        if uncovered_branches:
            errors.append(f"存在未覆盖分支点（且未合法豁免）：{list(uncovered_branches)}")

        weak_only = tuple(sorted((reg_tools & ref_tool_names) - strong_tools))
        if weak_only:
            msg = f"以下工具仅被 N选1 / any_of 弱引用覆盖，建议补齐强引用用例：{list(weak_only)}"
            if fail_on_weak_only:
                errors.append(msg)
            else:
                warnings.append(msg)

        return CoverageReport(
            passed=len(errors) == 0,
            tool_count=len(reg_tools),
            branch_count=len(reg_branches),
            case_count=case_count,
            uncovered_tools=uncovered_tools,
            weak_only_tools=weak_only,
            uncovered_branches=uncovered_branches,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )
