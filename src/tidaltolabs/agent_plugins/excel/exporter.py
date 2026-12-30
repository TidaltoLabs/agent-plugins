"""流式全量表格 Excel 导出执行器与能力积木门面（基于 Config 对象装配）。"""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import os
import tempfile
import uuid
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    ArtifactResult,
    CoreError,
    ToolResult,
    ToolRiskLevel,
    local_tool,
)
from tidaltolabs.agent_runtime.hitl_store import InMemoryHitlDraftStore

from tidaltolabs.agent_plugins._i18n import get_plugin_message, resolve_app_locale
from tidaltolabs.agent_plugins._version import __version__
from tidaltolabs.agent_plugins.excel.cells import sanitize_export_filename, sanitize_sheet_name
from tidaltolabs.agent_plugins.excel.config import (
    ExcelExportConfig,
    ExcelFormattingConfig,
    ExcelWriteConfig,
    WorkbookStyleConfig,
)
from tidaltolabs.agent_plugins.excel.dialects import SqlDialectAdapter, resolve_dialect_adapter
from tidaltolabs.agent_plugins.excel.hitl import build_excel_confirm_request
from tidaltolabs.agent_plugins.excel.ports import ExportArtifactMeta
from tidaltolabs.agent_plugins.excel.workbook import StreamingDualSheetWorkbookWriter
from tidaltolabs.agent_plugins.hitl_confirm import (
    HitlCallbacks,
    HitlConfirmConfig,
    HitlPolicyConfig,
    HitlUiDefaults,
    MultiRoundHitlConfirmHook,
    strip_protected_dict_keys,
)

TabularBatchFetcher = Callable[
    [dict[str, Any], AgentContext],
    Awaitable[tuple[list[str], Iterable[Sequence[Any]] | AsyncIterable[Sequence[Any]]]],
]

_SYNC_BATCH_SIZE = 256
logger = logging.getLogger(__name__)


def _pull_sync_batch(sync_it: Iterator[Sequence[Any]], batch_size: int) -> list[Sequence[Any]]:
    """在后台线程从同步迭代器中按批拉取数据，避免阻塞 asyncio 事件循环。"""
    out: list[Sequence[Any]] = []
    for _ in range(batch_size):
        try:
            row = next(sync_it)
        except StopIteration:
            break
        out.append(list(row))
    return out


class ExcelExportExecutor:
    """基于 XlsxWriter constant_memory 流式多 Sheet 的异步 Excel 导出执行器。"""

    def __init__(
        self,
        fetcher: TabularBatchFetcher,
        *,
        write: ExcelWriteConfig | None = None,
        formatting: ExcelFormattingConfig | None = None,
        sql_profile: Any = None,
        dialect: str | SqlDialectAdapter | None = None,
        writer_factory: Callable[..., Any] | None = None,
    ) -> None:
        w_cfg = write or ExcelWriteConfig()
        f_cfg = formatting or ExcelFormattingConfig()
        self._fetcher = fetcher
        self._write = w_cfg
        self._formatting = f_cfg
        self._sql_profile = sql_profile
        self._writer_factory = writer_factory
        self._dialect_adapter = resolve_dialect_adapter(dialect if dialect is not None else sql_profile)
        self._max_rows = max(1, int(w_cfg.max_rows))
        self._sheet_max_rows = max(1, min(1_048_575, int(w_cfg.sheet_max_rows)))
        self._is_cancelled = w_cfg.is_cancelled
        self._spool_to_disk = bool(w_cfg.spool_to_disk)
        self._temp_dir = Path(w_cfg.temp_dir) if w_cfg.temp_dir is not None else None
        self._escape_formulas = bool(w_cfg.escape_formulas)
        self._filename_builder = w_cfg.filename_builder
        self._limit_meta = w_cfg.limit_meta
        self._progress_interval_rows = max(0, int(w_cfg.progress_interval_rows))
        self._summary_style = f_cfg.summary_style
        self._header_resolver = f_cfg.header_resolver
        self._masked_headers = tuple(str(m) for m in f_cfg.masked_headers)
        self._row_transformer = f_cfg.row_transformer
        self._space_name = f_cfg.space_name
        self._scope_name_sanitizer = f_cfg.scope_name_sanitizer
        self._auto_render_sheet_partitions = bool(f_cfg.auto_render_sheet_partitions)
        self._extra_summary_sections = f_cfg.extra_summary_sections
        self._caliber_note_suffix = f_cfg.caliber_note_suffix

    @property
    def task_kind(self) -> str:
        return "excel_export"

    @property
    def sql_profile(self) -> Any:
        """返回当前执行器绑定的可选 `SafeSqlProfile`。"""
        return self._sql_profile

    @property
    def dialect_adapter(self) -> SqlDialectAdapter:
        """返回按 `dialect > sql_profile > ansi` 解析后的 SQL 方言适配器。"""
        return self._dialect_adapter

    async def _check_cancelled(self, ctx: AgentContext | None = None) -> None:
        if ctx is not None and await ctx.is_cancelled():
            raise asyncio.CancelledError("Excel 导出任务已被取消")
        if self._is_cancelled is not None and await self._is_cancelled():
            raise asyncio.CancelledError("Excel 导出任务已被取消")

    def _create_temp_xlsx_path(self) -> Path:
        if self._temp_dir is not None:
            self._temp_dir.mkdir(parents=True, exist_ok=True)
        fd, raw_path = tempfile.mkstemp(
            prefix="excel_export_",
            suffix=".xlsx",
            dir=str(self._temp_dir) if self._temp_dir is not None else None,
        )
        os.close(fd)
        return Path(raw_path)

    async def run(
        self,
        task_uid: str,
        payload: dict[str, Any],
        ctx: AgentContext,
        progress: Callable[[str, int, str], Awaitable[None]],
    ) -> ArtifactResult:
        """执行异步流式 Excel 导出（同步数据源在 `to_thread` 分批拉取防阻塞事件循环）。"""
        _ = task_uid
        title = str(payload.get("title") or "数据导出")
        default_sheet = "数据明细"
        default_summary = "数据说明与覆盖摘要" if self._summary_style == "rich" else "数据覆盖率与字段画像"
        sheet_name = sanitize_sheet_name(str(payload.get("sheet_name") or default_sheet), fallback=default_sheet)
        profile_sheet = sanitize_sheet_name(
            str(payload.get("summary_sheet_name") or payload.get("profile_sheet_name") or default_summary),
            fallback="字段画像",
        )

        await self._check_cancelled(ctx)
        await progress("querying_data", 25, "正在拉取待导出全量数据集")
        columns, rows_iter = await self._fetcher(payload, ctx)
        if not columns:
            raise CoreError("EXCEL_EMPTY_COLUMNS", "导出表头列不能为空", status_code=400)

        if self._header_resolver is not None:
            resolved_disp, resolved_masked = self._header_resolver(columns, payload, ctx)
            display_headers = list(resolved_disp)
            masked_headers = [*self._masked_headers, *resolved_masked, *(payload.get("masked_headers") or ())]
        else:
            display_headers = list(columns)
            masked_headers = [*self._masked_headers, *(payload.get("masked_headers") or ())]

        eff_space = (
            self._space_name(payload, ctx)
            if callable(self._space_name)
            else (self._space_name or str(payload.get("space_name") or ""))
        )
        eff_limit_meta: Mapping[str, Any] | None
        if callable(self._limit_meta):
            eff_limit_meta = self._limit_meta(payload, ctx)
        elif self._limit_meta is not None:
            eff_limit_meta = self._limit_meta
        else:
            raw_lm = payload.get("limit_meta")
            eff_limit_meta = raw_lm if isinstance(raw_lm, Mapping) else None

        await self._check_cancelled(ctx)
        await progress("writing_workbook", 70, "正在以 StreamingDualSheetWorkbookWriter 流式构建 Excel 工作簿")

        tmp_path: Path | None = None
        buf: io.BytesIO | None = None
        if self._spool_to_disk:
            tmp_path = await asyncio.to_thread(self._create_temp_xlsx_path)
            target_dest: Path | io.BytesIO = tmp_path
        else:
            buf = io.BytesIO()
            target_dest = buf

        writer: Any = None
        factory = self._writer_factory or StreamingDualSheetWorkbookWriter
        try:
            writer = await asyncio.to_thread(
                factory,
                target_dest,
                display_headers=display_headers,
                raw_headers=columns,
                write_config=ExcelWriteConfig(
                    max_rows=self._max_rows,
                    sheet_max_rows=self._sheet_max_rows,
                    escape_formulas=self._escape_formulas,
                    limit_meta=eff_limit_meta,
                ),
                style_config=WorkbookStyleConfig(
                    masked_headers=masked_headers,
                    title=title,
                    space_name=eff_space,
                    data_sheet_name=sheet_name,
                    summary_sheet_name=profile_sheet,
                    scope_name_sanitizer=self._scope_name_sanitizer,
                    summary_style=self._summary_style,
                    row_transformer=self._row_transformer,
                    extra_summary_sections=self._extra_summary_sections,
                    caliber_note_suffix=self._caliber_note_suffix,
                    auto_render_sheet_partitions=self._auto_render_sheet_partitions,
                ),
            )

            exported_rows = 0
            truncated = False
            batch: list[Sequence[Any]] = []
            if isinstance(rows_iter, AsyncIterable):
                try:
                    async for row in rows_iter:
                        if exported_rows >= self._max_rows:
                            truncated = True
                            break
                        batch.append(list(row))
                        exported_rows += 1
                        if self._progress_interval_rows > 0 and exported_rows % self._progress_interval_rows == 0:
                            pct = min(94, 70 + int(24 * exported_rows / max(1, self._max_rows)))
                            await progress("writing_workbook", pct, f"已流式写入 {exported_rows:,} 行明细")
                        if len(batch) >= _SYNC_BATCH_SIZE:
                            await self._check_cancelled(ctx)
                            chunk = list(batch)
                            batch.clear()
                            await asyncio.to_thread(writer.write_rows, chunk)
                finally:
                    aclose_fn = getattr(rows_iter, "aclose", None)
                    if callable(aclose_fn):
                        aclose_res = aclose_fn()
                        if inspect.isawaitable(aclose_res):
                            await aclose_res
                if batch:
                    await self._check_cancelled(ctx)
                    await asyncio.to_thread(writer.write_rows, batch)
            else:
                # P0-13：同步 Iterable 通过 asyncio.to_thread 分批拉取，严禁阻塞事件循环
                sync_it = iter(rows_iter)
                try:
                    while True:
                        await self._check_cancelled(ctx)
                        remain = self._max_rows - exported_rows
                        if remain <= 0:
                            probe = await asyncio.to_thread(_pull_sync_batch, sync_it, 1)
                            if probe:
                                truncated = True
                            break
                        pull_n = min(_SYNC_BATCH_SIZE, remain)
                        pulled = await asyncio.to_thread(_pull_sync_batch, sync_it, pull_n)
                        if not pulled:
                            break
                        prev_rows = exported_rows
                        exported_rows += len(pulled)
                        await asyncio.to_thread(writer.write_rows, pulled)
                        if self._progress_interval_rows > 0 and (exported_rows // self._progress_interval_rows) > (
                            prev_rows // self._progress_interval_rows
                        ):
                            pct = min(94, 70 + int(24 * exported_rows / max(1, self._max_rows)))
                            await progress("writing_workbook", pct, f"已流式写入 {exported_rows:,} 行明细")
                finally:
                    close_fn = getattr(sync_it, "close", None)
                    if callable(close_fn):
                        await asyncio.to_thread(close_fn)
                    elif hasattr(rows_iter, "close") and callable(rows_iter.close):
                        await asyncio.to_thread(rows_iter.close)

            upstream_stats = getattr(rows_iter, "stats", None)
            if not truncated and bool(
                getattr(rows_iter, "truncated", False) or getattr(upstream_stats, "truncated", False)
            ):
                truncated = True

            if hasattr(writer, "finalize") and callable(writer.finalize):
                meta = await asyncio.to_thread(writer.finalize, truncated=truncated)
                if isinstance(meta, ExportArtifactMeta):
                    summary = dict(meta.summary)
                    summary.setdefault("rowCount", meta.row_count)
                    summary.setdefault("truncated", meta.truncated)
                    if meta.sheet_names:
                        summary.setdefault("sheetNames", list(meta.sheet_names))
                elif isinstance(meta, Mapping):
                    summary = dict(meta)
                else:
                    summary = {}
            else:
                summary = await asyncio.to_thread(writer.close, truncated=truncated)
        except BaseException:
            if writer is not None:
                abort_fn = getattr(writer, "abort", None)
                if callable(abort_fn):
                    try:
                        await asyncio.shield(asyncio.to_thread(abort_fn))
                    except Exception as abort_exc:
                        logger.warning(
                            "[agent_plugins.excel] 导出写入器 abort() 执行异常: %s",
                            type(abort_exc).__name__,
                            exc_info=True,
                        )
            if tmp_path is not None:
                await asyncio.shield(asyncio.to_thread(tmp_path.unlink, True))
            raise

        if self._filename_builder is not None:
            raw_fname = str(self._filename_builder(title, payload, ctx) or "").strip()
            stem = raw_fname[:-5] if raw_fname.lower().endswith(".xlsx") else raw_fname
            out_filename = f"{sanitize_export_filename(stem, fallback='export', max_len=120)}.xlsx"
        else:
            out_filename = f"{sanitize_export_filename(title, fallback='export')}.xlsx"

        sum_payload: dict[str, Any] = {
            **summary,
            "title": title,
            "exportedRows": exported_rows,
            "truncated": truncated,
            "maxRowsLimit": self._max_rows,
        }
        if upstream_stats is not None:
            sum_payload["chunkStats"] = {
                "strategyName": getattr(upstream_stats, "strategy_name", ""),
                "chunked": bool(getattr(upstream_stats, "chunked", False)),
                "totalChunks": int(getattr(upstream_stats, "total_chunks", 0)),
                "completedChunks": int(getattr(upstream_stats, "completed_chunks", 0)),
                "totalRows": int(getattr(upstream_stats, "total_rows", 0)),
                "truncated": bool(getattr(upstream_stats, "truncated", False)),
                "fallbackReason": getattr(upstream_stats, "fallback_reason", None),
            }
        if tmp_path is not None:
            return ArtifactResult(
                filename=out_filename,
                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                file_path=tmp_path,
                delete_source_after_save=True,
                summary_payload=sum_payload,
            )
        assert buf is not None
        return ArtifactResult(
            filename=out_filename,
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            content=buf.getvalue(),
            summary_payload=sum_payload,
        )


class ExcelExportCapability:
    """流式全量表格 Excel 导出积木（统一通过 `ExcelExportConfig` 对象装配）。"""

    def __init__(
        self,
        fetcher: TabularBatchFetcher,
        *,
        config: ExcelExportConfig | None = None,
    ) -> None:
        self._fetcher = fetcher
        self._config = config or ExcelExportConfig()

    @property
    def name(self) -> str:
        return "excel"

    @property
    def version(self) -> str:
        return __version__

    @property
    def config(self) -> ExcelExportConfig:
        """返回当前 Excel 导出配置对象。"""
        return self._config

    def install(self, app: AgentRuntimeApp) -> None:
        """注册 Excel 执行器、全量导出委派工具及可选多轮 HITL 确认 Hook。"""
        write_cfg = self._config.write
        fmt_cfg = self._config.formatting
        hitl_cfg = self._config.hitl
        modes = frozenset(self._config.modes)
        protected_keys = tuple(hitl_cfg.protected_arg_keys)
        max_revisions = max(0, int(hitl_cfg.max_revisions))

        app.register_executor(
            ExcelExportExecutor(
                self._fetcher,
                write=write_cfg,
                formatting=fmt_cfg,
                sql_profile=self._config.sql_profile,
                dialect=self._config.dialect,
            )
        )
        app_locale = resolve_app_locale(app)
        eff_locale = app_locale or "zh"
        if hitl_cfg.require_confirmation:
            store = hitl_cfg.draft_store or InMemoryHitlDraftStore()
            app.register_hook(
                MultiRoundHitlConfirmHook(
                    HitlConfirmConfig(
                        tool_names=("delegate_excel_export",),
                        task_kind="excel_export",
                        draft_store=store,
                        request_builder=lambda draft, _ctx: build_excel_confirm_request(
                            draft,
                            spec=hitl_cfg.confirm_spec,
                            locale=app_locale,
                        ),
                        policy=HitlPolicyConfig(
                            confirm_policy=hitl_cfg.confirm_policy,
                            protected_arg_keys=protected_keys,
                            max_revisions=max_revisions,
                            modes=modes or None,
                        ),
                        callbacks=HitlCallbacks(
                            ambiguity_detector=hitl_cfg.ambiguity_detector,
                            dispatch_payload_builder=hitl_cfg.dispatch_payload_builder,
                            draft_inspector=hitl_cfg.draft_inspector,
                            draft_enricher=hitl_cfg.draft_enricher,
                            on_revise=hitl_cfg.on_revise,
                            on_before_confirm=hitl_cfg.on_before_confirm,
                            immediate_reply_builder=lambda _d, payload: get_plugin_message(
                                "excel.hitl.immediate_reply",
                                eff_locale,
                                title=payload.get("title", get_plugin_message("excel.hitl.default_title", eff_locale)),
                            ),
                        ),
                        ui=HitlUiDefaults(
                            expose_tool_name_in_metadata=hitl_cfg.expose_tool_name_in_metadata,
                            locale=app_locale,
                        ),
                    )
                )
            )

        schema_props: dict[str, Any] = {
            "title": {"type": "string", "description": "导出文件名标题"},
            "sheet_name": {"type": "string", "description": "工作表标签名"},
            "query": {"type": "object", "description": "透传给业务查询器的过滤条件"},
        }
        if hitl_cfg.require_confirmation:
            schema_props["columns"] = {
                "type": "array",
                "items": {"type": "string"},
                "description": "可选：待确认的导出字段表头列表",
            }
            schema_props["scope_desc"] = {"type": "string", "description": "可选：导出数据范围与过滤口径说明"}
            schema_props["estimated_rows"] = {"type": "integer", "description": "可选：预估导出行数"}

        @local_tool(
            name="delegate_excel_export",
            description="提交异步全量数据 Excel 导出任务（支持安全公式转义与上限流式写出）。",
            parameters_schema={
                "type": "object",
                "properties": schema_props,
                "required": ["title"],
            },
            modes=modes,
            risk_level=ToolRiskLevel.READ,
            pack="delivery",
            stage="导出明细",
            title="导出 Excel 文件",
        )
        async def delegate_excel_export(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            task_uid = f"xls_{uuid.uuid4().hex[:10]}"
            title = str(args.get("title") or "全量明细导出")
            exec_payload = {**dict(args), "taskUid": task_uid, "title": title}
            if ctx.dispatch_payload_store is not None:
                await ctx.dispatch_payload_store.stash(task_uid, exec_payload)
            summary_payload = strip_protected_dict_keys(exec_payload, protected_keys)
            return ToolResult(
                ok=True,
                text=f"已提交 Excel 导出任务「{title}」（{task_uid}）。",
                data={"taskUid": task_uid, "title": title},
                extra_events=[
                    {
                        "event": "async_task_created",
                        "data": {
                            "taskUid": task_uid,
                            "taskType": "excel_export",
                            "title": title,
                            "status": "queued",
                            "summaryPayload": summary_payload,
                        },
                    }
                ],
            )

        app.register_tool(delegate_excel_export)


__all__ = [
    "ExcelExportCapability",
    "ExcelExportExecutor",
    "TabularBatchFetcher",
]
