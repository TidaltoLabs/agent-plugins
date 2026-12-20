"""飞书（Feishu/Lark）Schema 2.0 卡片渲染、`@所有人` 标签净化、无损 Markdown 分页与终态交付。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from tidaltolabs.agent_plugins._i18n import (
    PluginLocale,
    extract_explicit_locale,
    get_plugin_message,
    resolve_plugin_locale,
)
from tidaltolabs.agent_plugins.im.sink import (
    PatchCardFn,
    ProcessCardState,
    ProcessStepView,
    SendCardFn,
)

logger = logging.getLogger(__name__)

DEFAULT_FEISHU_CARD_MAX_CHARS = 8000
DEFAULT_PROCESS_PREVIEW_MAX_CHARS = 1500
_MAX_FENCE_LINE_CHARS = 200
_SOFT_BREAK_CHARS = "。！？；.!?;，,、 "

_AT_TAG_OPEN_RE = re.compile(r"<(?=\s*/?\s*at\b)", re.IGNORECASE)
_MARKDOWN_SPECIAL_CHARS_RE = re.compile(r"([*_`\[\]])")
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")

_PROCESS_STEP_ICONS: dict[str, str] = {
    "running": "🔄",
    "ok": "✅",
    "cached": "✅",
    "blocked": "⏸️",
    "warn": "⚠️",
    "error": "⚠️",
}


def neutralize_mention_tags(text: str) -> str:
    """将文本中的 `<at ...>` / `</at>` 标签起始尖括号替换为全角 `＜`，防止借机器人 `@所有人`。"""
    if not text or "<" not in text:
        return text
    return _AT_TAG_OPEN_RE.sub("＜", text)


def neutralize_card_contents(card: Any) -> Any:
    """递归净化卡片下所有 `content` 字符串（兼容 `Mapping`/`tuple`），不影响 `behaviors`/`value`/`url`。"""
    if isinstance(card, Mapping):
        return {
            key: (
                neutralize_mention_tags(value)
                if key == "content" and isinstance(value, str)
                else neutralize_card_contents(value)
            )
            for key, value in card.items()
        }
    if isinstance(card, (list, tuple)):
        return [neutralize_card_contents(item) for item in card]
    return card


def escape_feishu_markdown(text: str) -> str:
    """转义飞书 Markdown 会解析的 `* _ ` [ ]` 特殊字符。"""
    return _MARKDOWN_SPECIAL_CHARS_RE.sub(r"\\\1", text)


def _is_fence_line(line: str) -> bool:
    """判断原始行是否为 Markdown 代码围栏，使用未 strip 的总长度以防范前置空白放大攻击。"""
    return len(line) <= _MAX_FENCE_LINE_CHARS and line.strip().startswith("```")


def _split_into_blocks(text: str) -> list[str]:
    lines = text.split("\n")
    blocks: list[str] = []
    current: list[str] = []
    in_code_block = False
    for line in lines:
        if _is_fence_line(line):
            in_code_block = not in_code_block
            current.append(line)
            continue
        if not in_code_block and line.strip() == "":
            if current:
                blocks.append("\n".join(current))
                current = []
            continue
        current.append(line)
    if current:
        blocks.append("\n".join(current))
    return blocks


def _split_long_line(line: str, limit: int) -> list[str]:
    """在单行超限时优先按中文/英文句读标点软切分，严格保证零字符丢失且相邻片之和大于 `limit`。"""
    parts: list[str] = []
    rest = line
    while len(rest) > limit:
        window = rest[:limit]
        cut = max(window.rfind(ch) for ch in _SOFT_BREAK_CHARS)
        if cut < limit // 2:
            cut = limit - 1
        parts.append(rest[: cut + 1])
        rest = rest[cut + 1 :]
    if rest:
        parts.append(rest)
    return parts


def _pack_lines(lines: list[str], max_chars: int, *, prefix: tuple[str, ...] = ()) -> list[str]:
    """按行贪心打包为不超过 `max_chars` 的分片，跨分片自动补齐并重开代码围栏与表格表头。"""
    fence_lines = [line for line in lines if _is_fence_line(line)]
    # 预留预算封顶为 `max_chars // 4` 作为结构性下限，防止畸形长围栏行触发分片爆炸
    reserve = min(max(len(line) for line in fence_lines) + 8, max_chars // 4) if fence_lines else 0
    fixed = sum(len(line) + 1 for line in prefix)
    budget = max(max_chars - fixed - reserve, 1)

    pieces: list[str] = []
    current: list[str] = []
    current_len = 0
    carried = 0
    opener: str | None = None

    def seal() -> str:
        closing = ["```"] if opener else []
        return "\n".join([*prefix, *current, *closing])

    for line in lines:
        for segment in _split_long_line(line, budget):
            seg_len = len(segment) + 1
            if len(current) > carried and current_len + seg_len > budget:
                pieces.append(seal())
                current = [opener] if opener else []
                carried = len(current)
                current_len = 0
            current.append(segment)
            current_len += seg_len
        if _is_fence_line(line):
            opener = None if opener else line

    if len(current) > carried:
        pieces.append(seal())
    return pieces or ["\n".join(lines)]


def _split_oversized_block(block: str, max_chars: int) -> list[str]:
    lines = block.split("\n")
    if len(lines) >= 3 and "|" in lines[0] and "|" in lines[1] and _TABLE_SEPARATOR_RE.match(lines[1]):
        header = tuple(lines[:2])
        if sum(len(line) + 1 for line in header) <= max_chars // 4:
            return _pack_lines(lines[2:], max_chars, prefix=header)
    return _pack_lines(lines, max_chars)


def split_markdown_for_cards(
    text: str,
    *,
    max_chars: int = DEFAULT_FEISHU_CARD_MAX_CHARS,
) -> list[str]:
    """将长 Markdown 回复按段落与代码围栏边界无损拆分为多张卡片分片。"""
    limit = max(16, int(max_chars))
    blocks = _split_into_blocks(text)
    if not blocks:
        return [text]

    chunks: list[str] = []
    current_parts: list[str] = []
    current_len = 0
    for block in blocks:
        joined_len = len(block) + (2 if current_parts else 0)
        if len(block) > limit:
            if current_parts:
                chunks.append("\n\n".join(current_parts))
            pieces = _split_oversized_block(block, limit)
            chunks.extend(pieces[:-1])
            current_parts, current_len = [pieces[-1]], len(pieces[-1])
            continue
        if current_parts and current_len + joined_len > limit:
            chunks.append("\n\n".join(current_parts))
            current_parts, current_len = [block], len(block)
        else:
            current_parts.append(block)
            current_len += joined_len
    if current_parts:
        chunks.append("\n\n".join(current_parts))
    return chunks


def _step_to_mapping(step: ProcessStepView | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(step, ProcessStepView):
        return {
            "step_id": step.step_id,
            "tool_name": step.tool_name,
            "title": step.title,
            "status": step.status,
            "count": step.count,
            "summary": step.summary,
        }
    return step


def build_feishu_process_card(
    steps: Sequence[ProcessStepView | Mapping[str, Any]],
    *,
    status_line: str | None = None,
    preview_text: str | None = None,
    header_title: str | None = None,
    header_template: str = "blue",
    preview_max_chars: int = DEFAULT_PROCESS_PREVIEW_MAX_CHARS,
    show_step_summary: bool = True,
    show_preview_text: bool = True,
    locale: str | None = None,
) -> dict[str, Any]:
    """构造支持原地 PATCH 的飞书 Schema 2.0 过程状态卡片（支持 `locale` 中英文默认文案）。"""
    eff_locale = resolve_plugin_locale(locale, default="zh")
    eff_status = status_line if status_line is not None else get_plugin_message("im.status.running", eff_locale)
    eff_header = header_title if header_title is not None else get_plugin_message("im.header.running", eff_locale)
    step_fallback = get_plugin_message("feishu.step_fallback", eff_locale)
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": eff_status or get_plugin_message("im.header.running", eff_locale) + "…"},
    ]
    if steps:
        lines: list[str] = []
        for raw_step in steps:
            s = _step_to_mapping(raw_step)
            st = str(s.get("status") or "running")
            icon = _PROCESS_STEP_ICONS.get(st, "🔄")
            title = escape_feishu_markdown(str(s.get("title") or s.get("tool_name") or step_fallback))
            line = f"{icon} {title}"
            count = int(s.get("count") or 1)
            if count > 1:
                line += f" ×{count}"
            if show_step_summary:
                summary = " ".join(str(s.get("summary") or "").splitlines()).strip()
                if summary:
                    line += f" — {escape_feishu_markdown(summary[:60])}"
            lines.append(line)
        elements.append({"tag": "markdown", "content": "\n".join(lines)})
    preview = (preview_text or "").strip() if show_preview_text else ""
    if preview:
        if len(preview) > preview_max_chars:
            preview = preview[:preview_max_chars] + "\n…"
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": preview})
    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": eff_header},
            "template": header_template,
        },
        "body": {"elements": elements},
    }
    res: dict[str, Any] = neutralize_card_contents(card)
    return res


class FeishuProcessCardRenderer:
    """`ProcessCardRenderer` 的飞书 Schema 2.0 默认实现（支持 `locale` 与 `bind_prompt_catalog`）。"""

    def __init__(
        self,
        *,
        preview_max_chars: int = DEFAULT_PROCESS_PREVIEW_MAX_CHARS,
        show_step_summary: bool = True,
        show_preview_text: bool = True,
        locale: str | None = None,
    ) -> None:
        self._preview_max_chars = max(100, int(preview_max_chars))
        self._show_step_summary = bool(show_step_summary)
        self._show_preview_text = bool(show_preview_text)
        explicit_loc = extract_explicit_locale(locale)
        self._explicit_catalog: PluginLocale | None = explicit_loc
        self._locale: PluginLocale = explicit_loc or "zh"

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `locale` 时自动跟随控制平面的 `PromptCatalog`。"""
        if self._explicit_catalog is None:
            self._locale = resolve_plugin_locale(catalog, default=self._locale)

    def render(self, state: ProcessCardState) -> dict[str, Any]:
        """将通用过程状态快照渲染为飞书 Schema 2.0 卡片。"""
        eff_header = state.header_title
        if self._locale == "en" and eff_header == "正在处理" and state.phase in {"running", "completed"}:
            eff_header = get_plugin_message("im.header.running", self._locale)
        return build_feishu_process_card(
            state.steps,
            status_line=state.status_line,
            preview_text=state.preview_text,
            header_title=eff_header,
            header_template=state.header_template,
            preview_max_chars=self._preview_max_chars,
            show_step_summary=self._show_step_summary,
            show_preview_text=self._show_preview_text,
            locale=self._locale,
        )


def build_feishu_text_reply_card(
    text: str,
    *,
    title: str | None = None,
    header_template: str = "blue",
    update_multi: bool = False,
    locale: str | None = None,
) -> dict[str, Any]:
    """构造飞书 Schema 2.0 终态回复卡片（可选声明 `update_multi=True` 用于原地替换过程卡）。"""
    eff_title = title if title is not None else get_plugin_message("feishu.assistant_title", locale)
    card: dict[str, Any] = {
        "schema": "2.0",
        "header": {"title": {"tag": "plain_text", "content": eff_title}, "template": header_template},
        "body": {"elements": [{"tag": "markdown", "content": text}]},
    }
    if update_multi:
        card["config"] = {"update_multi": True}
    res: dict[str, Any] = neutralize_card_contents(card)
    return res


def build_feishu_approval_card(
    summary: str,
    *,
    approve_value: Mapping[str, Any],
    reject_value: Mapping[str, Any],
    header_title: str | None = None,
    approve_label: str | None = None,
    reject_label: str | None = None,
    locale: str | None = None,
) -> dict[str, Any]:
    """构造飞书 Schema 2.0 交互式确认卡片（严格使用 `behaviors` 回调与 `update_multi=True`）。"""
    eff_locale = resolve_plugin_locale(locale, default="zh")
    eff_header = header_title if header_title is not None else get_plugin_message("feishu.approval.header", eff_locale)
    eff_approve = (
        approve_label if approve_label is not None else get_plugin_message("feishu.approval.approve", eff_locale)
    )
    eff_reject = reject_label if reject_label is not None else get_plugin_message("feishu.approval.reject", eff_locale)
    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": eff_header}, "template": "orange"},
        "body": {
            "elements": [
                {"tag": "markdown", "content": summary},
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": eff_approve},
                    "type": "primary",
                    "behaviors": [{"type": "callback", "value": dict(approve_value)}],
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": eff_reject},
                    "type": "default",
                    "behaviors": [{"type": "callback", "value": dict(reject_value)}],
                },
            ]
        },
    }
    res: dict[str, Any] = neutralize_card_contents(card)
    return res


def build_feishu_resolved_approval_card(
    summary: str,
    *,
    decision: Literal["approve", "reject"],
    locale: str | None = None,
) -> dict[str, Any]:
    """构造点击确认或取消后的静态终态审批卡片，原地移除交互按钮。"""
    eff_locale = resolve_plugin_locale(locale, default="zh")
    if decision == "approve":
        header_title = get_plugin_message("feishu.approval.resolved_approve_header", eff_locale)
        template = "green"
        status_line = get_plugin_message("feishu.approval.resolved_approve_status", eff_locale)
    else:
        header_title = get_plugin_message("feishu.approval.resolved_reject_header", eff_locale)
        template = "grey"
        status_line = get_plugin_message("feishu.approval.resolved_reject_status", eff_locale)
    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": header_title}, "template": template},
        "body": {
            "elements": [
                {"tag": "markdown", "content": summary},
                {"tag": "markdown", "content": status_line},
            ]
        },
    }
    res: dict[str, Any] = neutralize_card_contents(card)
    return res


def build_feishu_superseded_approval_card(
    summary: str,
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    """构造已被后续同类请求取代的已失效审批卡片。"""
    eff_locale = resolve_plugin_locale(locale, default="zh")
    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": get_plugin_message("feishu.approval.superseded_header", eff_locale),
            },
            "template": "grey",
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": summary},
                {"tag": "markdown", "content": get_plugin_message("feishu.approval.superseded_status", eff_locale)},
            ]
        },
    }
    res: dict[str, Any] = neutralize_card_contents(card)
    return res


async def deliver_final_card_reply(
    text: str,
    *,
    send_card_fn: SendCardFn,
    patch_card_fn: PatchCardFn | None = None,
    process_card_message_id: str | None = None,
    title: str | None = None,
    header_template: str = "blue",
    max_chars: int = DEFAULT_FEISHU_CARD_MAX_CHARS,
    neutralize_mentions: bool = False,
    card_transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    locale: str | None = None,
) -> list[str]:
    """终态卡片交付：超长无损分页，若存在过程卡则优先原地 PATCH 替换第一片，失败时降级新建。

    支持可选 `card_transform` 出站卡片后处理与 `neutralize_mentions=True` 再次执行 `<at>` 标签净化。
    """
    eff_locale = resolve_plugin_locale(locale, default="zh")
    eff_title = title if title is not None else get_plugin_message("feishu.assistant_title", eff_locale)
    parts = split_markdown_for_cards(text, max_chars=max_chars)
    total = len(parts)
    delivered_ids: list[str] = []

    def _finalize_card(card: dict[str, Any]) -> dict[str, Any]:
        out = card_transform(card) if card_transform is not None else card
        if neutralize_mentions:
            out = neutralize_card_contents(out)
        return out

    for idx, chunk in enumerate(parts, start=1):
        if total == 1:
            chunk_title = eff_title
        elif eff_locale == "en":
            chunk_title = f"{eff_title} ({idx}/{total})"
        else:
            chunk_title = f"{eff_title}（{idx}/{total}）"
        if idx == 1 and process_card_message_id and patch_card_fn is not None:
            patch_card = _finalize_card(
                build_feishu_text_reply_card(
                    chunk,
                    title=chunk_title,
                    header_template=header_template,
                    update_multi=True,
                    locale=eff_locale,
                )
            )
            patched = False
            try:
                patched = bool(await patch_card_fn(process_card_message_id, patch_card))
            except Exception:
                logger.warning(
                    "[im_feishu] 终态 PATCH 替换过程卡失败，降级发送新卡片：message_id=%s",
                    process_card_message_id,
                    exc_info=True,
                )
            if patched:
                delivered_ids.append(process_card_message_id)
                continue

        new_card = _finalize_card(
            build_feishu_text_reply_card(
                chunk,
                title=chunk_title,
                header_template=header_template,
                update_multi=False,
                locale=eff_locale,
            )
        )
        msg_id = await send_card_fn(new_card)
        if msg_id:
            delivered_ids.append(msg_id)
    return delivered_ids
