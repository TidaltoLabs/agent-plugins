"""异步后台任务交付卡片抽象协议、飞书渲染器与状态桥接器（零 `agent-runtime` 耦合）。"""

from __future__ import annotations

import contextlib
import copy
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar
from urllib.parse import urlparse

from tidaltolabs.agent_protocol import (
    AsyncTaskCreatedPayload,
    AsyncTaskUpdatedPayload,
    SseEventFrame,
)

from tidaltolabs.agent_plugins._i18n import (
    PluginLocale,
    extract_explicit_locale,
    get_plugin_message,
    resolve_plugin_locale,
)
from tidaltolabs.agent_plugins.hitl_config import _KeyedAsyncLockPool
from tidaltolabs.agent_plugins.im.feishu import escape_feishu_markdown, neutralize_card_contents
from tidaltolabs.agent_plugins.im.sink import PatchCardFn, SendCardFn

logger = logging.getLogger(__name__)

DeliveryCardPhase = Literal["queued", "running", "succeeded", "failed", "cancelled"]
CardT_co = TypeVar("CardT_co", covariant=True)
_TERMINAL_PHASES: frozenset[DeliveryCardPhase] = frozenset({"succeeded", "failed", "cancelled"})

_HEADER_TEMPLATES: dict[DeliveryCardPhase, str] = {
    "queued": "blue",
    "running": "blue",
    "succeeded": "green",
    "failed": "red",
    "cancelled": "grey",
}


def _normalize_phase(status: str) -> DeliveryCardPhase:
    norm = str(status or "queued").strip().lower()
    if norm in {"succeeded", "completed", "done", "ok"}:
        return "succeeded"
    if norm in {"failed", "error", "expired", "interrupted"}:
        return "failed"
    if norm in {"cancelled", "canceled"}:
        return "cancelled"
    if norm in {"running", "in_progress", "processing"}:
        return "running"
    return "queued"


@dataclass(frozen=True)
class TaskDeliveryCardView:
    """跨渠道统一的异步任务交付卡片只读视图快照。"""

    task_uid: str
    task_type: str
    title: str
    status: str
    phase: DeliveryCardPhase
    header_title: str
    header_template: str
    status_line: str
    stage: str | None = None
    progress_pct: int | None = None
    artifact_filename: str | None = None
    artifact_url: str | None = None
    error_message: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class TaskDeliveryCardRenderer(Protocol[CardT_co]):
    """异步任务交付卡片渲染器协议（任意 IM 渠道只需实现此单方法即可接入桥接器）。"""

    def render_task_card(self, view: TaskDeliveryCardView) -> CardT_co:
        """将异步任务交付视图快照渲染为目标 IM 渠道卡片负载。"""
        ...


def _is_safe_http_url(url: str) -> bool:
    """仅放行包含有效 `netloc` 的 `http://` 或 `https://` URL，阻断 `javascript:` / `data:` 注入。"""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


class FeishuTaskDeliveryCardRenderer:
    """基于飞书 Schema 2.0 的默认异步任务交付卡片渲染器（支持中英双语与 `@所有人` 净化）。"""

    def __init__(self, *, locale: str | None = None) -> None:
        explicit = extract_explicit_locale(locale)
        self._explicit_catalog: PluginLocale | None = explicit
        self._locale: PluginLocale = explicit or "zh"

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `locale` 时自动跟随控制平面的 `PromptCatalog`。"""
        if self._explicit_catalog is None:
            self._locale = resolve_plugin_locale(catalog, default=self._locale)

    def render_task_card(self, view: TaskDeliveryCardView) -> dict[str, Any]:
        """将 `TaskDeliveryCardView` 渲染为飞书 Schema 2.0 卡片字典。"""
        loc = self._locale
        elements: list[dict[str, Any]] = [
            {"tag": "markdown", "content": view.status_line},
        ]
        detail_lines: list[str] = []
        if view.title:
            detail_lines.append(f"**{escape_feishu_markdown(view.title)}**")
        if view.stage:
            detail_lines.append(
                f"{get_plugin_message('delivery.stage_label', loc)}：{escape_feishu_markdown(view.stage)}"
            )
        if view.progress_pct is not None:
            pct = max(0, min(100, int(view.progress_pct)))
            detail_lines.append(f"{get_plugin_message('delivery.progress_label', loc)}：{pct}%")
        if view.artifact_filename:
            art_lbl = get_plugin_message("delivery.artifact_label", loc)
            detail_lines.append(f"{art_lbl}：{escape_feishu_markdown(view.artifact_filename)}")
        if view.error_message:
            detail_lines.append(
                f"{get_plugin_message('delivery.error_label', loc)}：{escape_feishu_markdown(view.error_message)}"
            )
        if view.task_uid:
            detail_lines.append(f"{get_plugin_message('delivery.task_id_label', loc)}：`{view.task_uid}`")
        if detail_lines:
            elements.append({"tag": "markdown", "content": "\n".join(detail_lines)})

        if view.artifact_url:
            if _is_safe_http_url(view.artifact_url):
                elements.append(
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": get_plugin_message("delivery.download_label", loc)},
                        "type": "primary",
                        "url": view.artifact_url.strip(),
                    }
                )
            else:
                logger.warning(
                    "[im_delivery] 已拦截非 http/https 的产物下载链接：task_uid=%s url_preview=%r",
                    view.task_uid,
                    view.artifact_url[:64],
                )

        card: dict[str, Any] = {
            "schema": "2.0",
            "config": {"update_multi": True},
            "header": {
                "title": {"tag": "plain_text", "content": view.header_title},
                "template": view.header_template,
            },
            "body": {"elements": elements},
        }
        res: dict[str, Any] = neutralize_card_contents(card)
        return res


def _payload_to_mapping(
    payload: AsyncTaskCreatedPayload | AsyncTaskUpdatedPayload | Mapping[str, Any],
) -> dict[str, Any]:
    if isinstance(payload, (AsyncTaskCreatedPayload, AsyncTaskUpdatedPayload)):
        return payload.model_dump(by_alias=True, exclude_none=True)
    return dict(payload)


def _extract_artifact_fields(raw_artifact: Any) -> tuple[str | None, str | None]:
    if raw_artifact is None:
        return None, None
    if hasattr(raw_artifact, "model_dump"):
        art_map: Mapping[str, Any] = raw_artifact.model_dump(by_alias=True, exclude_none=True)
    elif isinstance(raw_artifact, Mapping):
        art_map = raw_artifact
    else:
        return None, None
    filename = art_map.get("filename") or art_map.get("file_name")
    url = art_map.get("downloadUrl") or art_map.get("download_url") or art_map.get("url")
    return (
        str(filename) if isinstance(filename, str) and filename.strip() else None,
        str(url) if isinstance(url, str) and url.strip() else None,
    )


class AsyncTaskDeliveryCardBridge:
    """将协议 `AsyncTaskCreatedPayload` / `AsyncTaskUpdatedPayload` 投影为 IM 异步任务卡片的 Fail-Open 桥接器。"""

    def __init__(
        self,
        renderer: TaskDeliveryCardRenderer[Any],
        send_card_fn: SendCardFn,
        patch_card_fn: PatchCardFn | None = None,
        *,
        locale: str | None = None,
        task_card_ids: dict[str, str] | None = None,
    ) -> None:
        self._renderer = renderer
        self._send_card_fn = send_card_fn
        self._patch_card_fn = patch_card_fn
        explicit = extract_explicit_locale(locale)
        self._explicit_catalog: PluginLocale | None = explicit
        self._locale: PluginLocale = explicit or "zh"
        self._card_ids: dict[str, str] = task_card_ids if task_card_ids is not None else {}
        self._task_meta: dict[str, dict[str, Any]] = {}
        self._lock_pool = _KeyedAsyncLockPool()

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `locale` 时自动跟随控制平面的 `PromptCatalog`（浅拷贝 renderer 防污染）。"""
        if self._explicit_catalog is None:
            self._locale = resolve_plugin_locale(catalog, default=self._locale)
        if (
            hasattr(self._renderer, "bind_prompt_catalog")
            and getattr(self._renderer, "_explicit_catalog", None) is None
        ):
            try:
                cloned_renderer = copy.copy(self._renderer)
            except Exception:
                logger.warning("[im_delivery] 浅拷贝共享 renderer 失败，跳过语种传播", exc_info=True)
            else:
                cloned_renderer.bind_prompt_catalog(catalog)
                self._renderer = cloned_renderer

    def _build_view(self, data: Mapping[str, Any], *, prev: Mapping[str, Any] | None = None) -> TaskDeliveryCardView:
        loc = self._locale
        task_uid = str(data.get("taskUid") or data.get("task_uid") or (prev or {}).get("taskUid") or "")
        task_type = str(data.get("taskType") or data.get("task_type") or (prev or {}).get("taskType") or "async_task")
        title = str(data.get("title") or (prev or {}).get("title") or get_plugin_message("delivery.default_title", loc))
        status = str(data.get("status") or (prev or {}).get("status") or "queued")
        phase = _normalize_phase(status)
        raw_stage = data.get("stage")
        stage = str(raw_stage) if isinstance(raw_stage, str) and raw_stage.strip() else None
        raw_pct = data.get("progressPct") if "progressPct" in data else data.get("progress_pct")
        progress_pct = (
            int(raw_pct)
            if isinstance(raw_pct, (int, float)) and not isinstance(raw_pct, bool) and math.isfinite(float(raw_pct))
            else None
        )
        artifact_filename, artifact_url = _extract_artifact_fields(data.get("artifact"))
        if artifact_filename is None and isinstance(prev, Mapping):
            prev_art = prev.get("artifactFilename")
            artifact_filename = str(prev_art) if isinstance(prev_art, str) else None
        if artifact_url is None and isinstance(prev, Mapping):
            prev_url = prev.get("artifactUrl")
            artifact_url = str(prev_url) if isinstance(prev_url, str) else None

        raw_err = data.get("errorMessage") if "errorMessage" in data else data.get("error_message")
        error_message = str(raw_err) if isinstance(raw_err, str) and raw_err.strip() else None

        summary = data.get("summaryPayload") if "summaryPayload" in data else data.get("summary_payload")
        meta = dict(summary) if isinstance(summary, Mapping) else dict((prev or {}).get("metadata") or {})

        return TaskDeliveryCardView(
            task_uid=task_uid,
            task_type=task_type,
            title=title,
            status=status,
            phase=phase,
            header_title=get_plugin_message(f"delivery.header.{phase}", loc),
            header_template=_HEADER_TEMPLATES[phase],
            status_line=get_plugin_message(f"delivery.status.{phase}", loc),
            stage=stage,
            progress_pct=progress_pct,
            artifact_filename=artifact_filename,
            artifact_url=artifact_url,
            error_message=error_message,
            metadata=meta,
        )

    def _remember_view(self, view: TaskDeliveryCardView) -> None:
        if not view.task_uid:
            return
        self._task_meta[view.task_uid] = {
            "taskUid": view.task_uid,
            "taskType": view.task_type,
            "title": view.title,
            "status": view.status,
            "artifactFilename": view.artifact_filename,
            "artifactUrl": view.artifact_url,
            "metadata": dict(view.metadata),
        }

    def _is_terminal_task(self, task_uid: str) -> bool:
        """判断指定 `task_uid` 是否已到达终态（succeeded / failed / cancelled，含 expired 映射）。"""
        prev = self._task_meta.get(task_uid)
        if not prev:
            return False
        return _normalize_phase(str(prev.get("status") or "")) in _TERMINAL_PHASES

    def get_card_message_id(self, task_uid: str) -> str | None:
        """返回指定 `task_uid` 已关联的 IM 卡片消息 ID（不存在时返回 `None`）。"""
        return self._card_ids.get(task_uid)

    async def on_task_created(
        self,
        payload: AsyncTaskCreatedPayload | Mapping[str, Any],
    ) -> str | None:
        """消费 `async_task_created` 载荷并发送初始异步任务卡片（per-`task_uid` 串行且终态单调防回滚）。"""
        try:
            data = _payload_to_mapping(payload)
            task_uid = str(data.get("taskUid") or data.get("task_uid") or "")
        except Exception:
            logger.warning("[im_delivery] 构建异步任务创建卡片失败（Fail-Open）", exc_info=True)
            return None

        lock_ctx = self._lock_pool.acquire(task_uid) if task_uid else contextlib.nullcontext()
        async with lock_ctx:
            existing_id = self._card_ids.get(task_uid) if task_uid else None
            if task_uid and self._is_terminal_task(task_uid):
                logger.debug(
                    "[im_delivery] 任务已达终态，忽略重放的创建事件以防卡片回滚：task_uid=%s",
                    task_uid,
                )
                return existing_id

            try:
                view = self._build_view(data, prev=self._task_meta.get(task_uid) if existing_id else None)
                card = self._renderer.render_task_card(view)
            except Exception:
                logger.warning("[im_delivery] 构建异步任务创建卡片失败（Fail-Open）", exc_info=True)
                return None

            if existing_id:
                self._remember_view(view)
                if self._patch_card_fn is not None:
                    try:
                        await self._patch_card_fn(existing_id, card)
                    except Exception:
                        logger.warning(
                            "[im_delivery] 重复创建事件 PATCH 卡片失败（Fail-Open，保持幂等不重发）："
                            "task_uid=%s message_id=%s",
                            view.task_uid,
                            existing_id,
                            exc_info=True,
                        )
                return existing_id

            try:
                msg_id = await self._send_card_fn(card)
            except Exception:
                logger.warning(
                    "[im_delivery] 创建异步任务卡片失败（Fail-Open）：task_uid=%s", view.task_uid, exc_info=True
                )
                return None
            if msg_id:
                self._remember_view(view)
                if view.task_uid:
                    self._card_ids[view.task_uid] = msg_id
            return msg_id

    async def on_task_updated(
        self,
        payload: AsyncTaskUpdatedPayload | Mapping[str, Any],
    ) -> str | None:
        """消费 `async_task_updated` 载荷；按 `task_uid` 串行且终态单调保护，优先原地 PATCH 既有卡片。"""
        try:
            data = _payload_to_mapping(payload)
            task_uid = str(data.get("taskUid") or data.get("task_uid") or "")
        except Exception:
            logger.warning("[im_delivery] 构建异步任务更新卡片失败（Fail-Open）", exc_info=True)
            return None

        lock_ctx = self._lock_pool.acquire(task_uid) if task_uid else contextlib.nullcontext()
        async with lock_ctx:
            prev = self._task_meta.get(task_uid) if task_uid else None
            if task_uid and prev:
                prev_raw_status = str(prev.get("status") or "").strip().lower()
                prev_phase = _normalize_phase(prev_raw_status)
                if prev_phase in _TERMINAL_PHASES:
                    incoming_status = str(data.get("status") or prev.get("status") or "queued")
                    incoming_raw_status = incoming_status.strip().lower()
                    incoming_phase = _normalize_phase(incoming_status)
                    is_failed_expired_conflict = (
                        prev_raw_status in {"failed", "expired"}
                        and incoming_raw_status in {"failed", "expired"}
                        and incoming_raw_status != prev_raw_status
                    )
                    if incoming_phase != prev_phase or is_failed_expired_conflict:
                        logger.debug(
                            "[im_delivery] 任务已达终态，忽略回滚或跨终态更新以防卡片覆盖："
                            "task_uid=%s prev=%s incoming=%s",
                            task_uid,
                            prev_raw_status,
                            incoming_raw_status,
                        )
                        return self._card_ids.get(task_uid)

            try:
                view = self._build_view(data, prev=prev)
                self._remember_view(view)
                card = self._renderer.render_task_card(view)
            except Exception:
                logger.warning("[im_delivery] 构建异步任务更新卡片失败（Fail-Open）", exc_info=True)
                return None

            existing_id = self._card_ids.get(view.task_uid)
            if existing_id and self._patch_card_fn is not None:
                try:
                    ok = bool(await self._patch_card_fn(existing_id, card))
                    if ok:
                        return existing_id
                except Exception:
                    logger.warning(
                        "[im_delivery] PATCH 异步任务卡片失败，降级新发（Fail-Open）：task_uid=%s message_id=%s",
                        view.task_uid,
                        existing_id,
                        exc_info=True,
                    )
            try:
                msg_id = await self._send_card_fn(card)
            except Exception:
                logger.warning(
                    "[im_delivery] 发送异步任务更新卡片失败（Fail-Open）：task_uid=%s", view.task_uid, exc_info=True
                )
                return None
            if msg_id and view.task_uid:
                self._card_ids[view.task_uid] = msg_id
            return msg_id

    async def on_frame(self, frame: SseEventFrame) -> str | None:
        """直接消费 `SseEventFrame`（仅处理 `async_task_created` 与 `async_task_updated`）。"""
        payload = frame.payload
        if isinstance(payload, AsyncTaskCreatedPayload) or frame.event == "async_task_created":
            return await self.on_task_created(payload)  # type: ignore[arg-type]
        if isinstance(payload, AsyncTaskUpdatedPayload) or frame.event == "async_task_updated":
            return await self.on_task_updated(payload)  # type: ignore[arg-type]
        return None


__all__ = [
    "AsyncTaskDeliveryCardBridge",
    "DeliveryCardPhase",
    "FeishuTaskDeliveryCardRenderer",
    "TaskDeliveryCardRenderer",
    "TaskDeliveryCardView",
]
