# agent-plugins 跨仓对接与集成契约

`agent-plugins` 位于 `agent-kit` 的 L2 插件积木层，既可以直接消费 L0/L1 包能力，也能与外部 `TidaltoLabs/markdown-kit`（`tidaltolabs-morphdoc`）及业务宿主的特定数据源无缝拼接。

---

## 1. 跨仓协作矩阵

```mermaid
flowchart LR
    AP["agent-protocol (Hitl / Task / Audit / SSE)"]
    AC["agent-core (Capability / Hook / AsyncExecutionHandler)"]
    AR["agent-runtime (Redis / Store / AsyncJobManager / ScheduleRunner)"]
    AL["agent-llm (LlmRouter / run_judgment)"]
    MK["markdown-kit (tidaltolabs-morphdoc>=0.8.1,<1.0)"]
    PL["agent-plugins (8 大 extras)"]

    PL -- "挂载" --> AC
    PL -- "复用分布式存储与调度" --> AR
    PL -- "调用推理与语义复核" --> AL
    PL -- "遵循 HITL/Task/Event 契约" --> AP
    PL -- "PdfRenderClient / strip_loopback_assets" --> MK
```

---

## 2. 重点接缝与接入注意事项

### 2.1 `hitl_confirm` <-> `@tidaltolabs/agent-state` (`hitl-form.ts`)

- `MultiRoundHitlConfirmHook` 发出暂停卡时，默认将 `draft_id` 置入 `HitlRequestPayload.request_id`，并在 `metadata` 中自动写入 `taskKind`、`toolName`（受 `expose_tool_name_in_metadata` 控制）、`round`、`maxRevisions`、`revisionsExhausted`（以及业务通过 `draft_inspector` 等额外追加的键）。
- 前端 `@tidaltolabs/agent-state` 通过 `getHitlRevisionMeta`（自动兼容 `roundNum ?? round`）与 `buildSafeHitlResolution` 消费这些状态并安全剥离 `DEFAULT_PROTECTED_HITL_KEYS` 与可选 `metadata.protectedKeys`，防止服务端保留参数被客户端覆写。

### 2.2 `excel` 导出与宿主数据源对接

- 宿主无需复制导出核心逻辑，仅需提供两个接口给 `ExcelExportCapability`：
  1. `fetcher: TabularBatchFetcher`：可结合 `agent-plugins[excel]` 内置的 `analyze_plain_select` + `DateRangeChunkStrategy` / `KeyPrefixBucketChunkStrategy` + `stream_chunked_export_rows`，搭配 `safe-sql` 的 `extract_select_physical_columns` / `inject_hidden_select_columns` 与权限脱敏逻辑，输出流式批行；
  2. 可选 `row_transformer`、`header_resolver`、`extra_summary_sections`、`caliber_note_suffix`：把业务别名、行级权限星号掩码、追加口径说明注入 `StreamingDualSheetWorkbookWriter`。
- 大文件导出时开启 `spool_to_disk=True`（默认），`ExcelExportExecutor` 会返回带 `file_path`（`delete_source_after_save=True`）的 `ArtifactResult`，直接走 `agent-runtime.LocalFsArtifactStore.save_file` 零额外内存拷贝入库。

### 2.3 `report` + `pdf` <-> `tidaltolabs-morphdoc`

- `PdfRenderClient` 已依赖 `tidaltolabs-morphdoc>=0.8.1,<1.0`，默认开启 `strip_loopback_assets=True`，使用 `tidaltolabs.morphdoc.strip_loopback_assets` 状态机直接净化预览 HTML；
- 若业务需要固定公文规范，直接在初始化 `PdfRenderClient(base_url, locked_theme=...)` 与 `ReportPlanHitlSpec(locked_theme=..., locked_output_format=...)` 时锁死即可。

### 2.4 `safety` / `gateway` <-> `agent-llm` / `agent-runtime`

- `SemanticSafetyRechecker` 底层通过 `agent_llm.run_judgment` 执行强约束二分类判定，确保与主模型解耦且支持严格超时；
- `RedisQuotaStoreAdapter` 与 `RedisHitlDraftStore` 在无 Redis 单测中可无缝替换为 `InMemoryQuotaStore` 与 `InMemoryHitlDraftStore`。
