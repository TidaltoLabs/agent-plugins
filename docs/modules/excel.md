# Excel 导出、大表分片与粒度护栏 (`excel`)

`agent-plugins[excel]` 面向企业级百万行级明细导出场景，解决普通单次 SQL 查询导出触发网关超时、OOM、公式注入、聚合表误导出以及多工作表摘要缺失等问题。

---

## 1. 核心流程架构

```mermaid
flowchart LR
    Tool["SQL 查询工具历史"] --> Capture["ExportCandidateCaptureHook + DefaultExportSqlCapturePolicy"]
    Capture --> Fast["GranularityAwareFastlaneGuard (防把统计结果误当明细重复导出)"]
    Fast --> Insp["ExcelHitlGranularityInspector (粒度自愈与探测 SQL 拦截)"]
    Insp --> Chunker["analyze_plain_select -> DateRange / KeyPrefixBucketChunkStrategy"]
    Chunker --> Stream["stream_chunked_export_rows (产出 ChunkExecutionStats)"]
    Stream --> Writer["StreamingDualSheetWorkbookWriter (自动多 Sheet 拆分 + 覆盖率摘要)"]
```

---

## 2. `StreamingDualSheetWorkbookWriter` 与 `ExcelExportExecutor` (`exporter.py`)

### 2.1 `StreamingDualSheetWorkbookWriter`

基于 `XlsxWriter(..., {"constant_memory": True})` 实现流式低内存写入，支持超限自动切换多个明细 Sheet（`_1`, `_2`, ...），并自动生成“数据说明与覆盖摘要”工作表：

- **`__init__` 关键参数**：
  - `output_path: Path | str | io.BytesIO`
  - `display_headers: Sequence[str]`、`raw_headers: Sequence[str]`、`masked_headers: Sequence[str] = ()`
  - `title: str = '全量数据导出'`、`space_name: str = ''`
  - `max_rows_limit: int = 50000`、`sheet_max_rows: int = 1000000`（单 Sheet 达到此行阈值自动新建下一个 Sheet）
  - `summary_style: Literal['rich', 'profile'] = 'rich'`（`'rich'` 渲染富业务摘要：口径说明、来源数据域、字段覆盖率与脱敏清单；`'profile'` 为轻量列画像）
  - `row_transformer: Callable[[Sequence[Any]], Sequence[Any]] | None = None`（写出前按行转换/行级组织脱敏）
  - `auto_render_sheet_partitions: bool = True`（当实际写入 > 1 个 Sheet 时，摘要 Sheet 自动渲染「多工作表分片明细」表格并追加分片口径说明）
  - `extra_summary_sections` 与 `caliber_note_suffix` 均支持传静态值或 **`Callable[[Mapping[str, Any]], ...]` 延迟回调**（于 `close()` 获得 `sheetPartitions` 等统计汇总后调用）。
  - `escape_formulas: bool = True`（通过 `normalize_excel_cell` 与 `sanitize_spreadsheet_cell` 拦截以 `=`, `+`, `-`, `@`, `\t`, `\r` 开头的公式注入）。
- **方法**：`write_rows(rows) -> int`、`close(*, truncated=False, ...) -> dict[str, Any]`（`RichCoverageProfiler.build_summary()` 返回标准 `camelCase` 键字典）、`abort() -> None`。

### 2.2 `ExcelExportExecutor` & `ExcelExportCapability`

- **`ExcelExportExecutor`** 除接收 `fetcher: TabularBatchFetcher` 外，已全面开放以下扩展钩子（免去宿主继承重写私有逻辑）：
  - `max_rows: int = 50000`、`sheet_max_rows: int = 1000000`、`spool_to_disk: bool = True`、`temp_dir: str | Path | None = None`、`progress_interval_rows: int = 5000`
  - `summary_style: Literal['rich', 'profile'] = 'profile'`
  - `header_resolver: Callable[[Sequence[str], Mapping[str, Any], AgentContext], tuple[Sequence[str], Sequence[str]]] | None = None`
  - `masked_headers`、`row_transformer`、`space_name`、`scope_name_sanitizer`、`limit_meta`、`escape_formulas`、`filename_builder`、`auto_render_sheet_partitions`、`extra_summary_sections`、`caliber_note_suffix`。
- **`ExcelExportCapability`** 将 `ExcelExportExecutor` 封装为工具与 `AsyncExecutionHandler`，并可配置 `require_confirmation=True` + `MultiRoundHitlConfirmHook` 参数（含 `ExcelExportHitlSpec`、`draft_inspector`、`draft_enricher`、`on_revise`、`on_before_confirm`）。

---

## 3. 大表分片查询引擎 (`chunker.py`)

针对 StarRocks / 数仓大查询自动切片拉取，避免 `SELECT MIN/MAX FROM (SELECT alias...)` 破坏别名或忽略热点日期倾斜：

1. **`analyze_plain_select(sql: str) -> PlainSelectContext`**：无子查询包裹地原位剖析顶层 `SELECT ... FROM ... WHERE ... ORDER BY ... LIMIT ...` 结构。
2. **`prepare_export_sql(sql, *, max_rows=1000000, strip_sample_limit=False, sample_limit_threshold=1000, preserve_dynamic_column=None) -> PreparedExportSql`**：规范外层采样 `LIMIT`，可保留/重写所需物理分片列。
3. **内置分片策略（`ExportChunkStrategy`）**：
   - **`DateRangeChunkStrategy(date_column=None, *, bucket='day', target_rows_per_chunk=50000, max_chunks=128, min_rows_to_chunk=2000, allow_joins=False, max_probe_groups=2048)`**：当 `date_column=None` 时自动从 SQL 谓词识别日期列，按真实 `GROUP BY` 行数贪心打包成均衡分片。
   - **`KeyPrefixBucketChunkStrategy(column, *, prefix_length=6, cast_type='STRING', null_sentinel='__NULL__', null_label='空值组', merge_empty_with_null=True, escape_backslash=False, target_rows_per_chunk=50000, max_buckets=128, min_rows_to_chunk=2000, allow_joins=False)`**：按组织/编码前缀分桶，自动用 `IN (...)` 合并离散桶，并将 `''` 与 `IS NULL` 归入兜底空值桶。
   - **`ChainedChunkStrategy(strategies, *, name='chained')`**：按优先级串联多种策略，前者无法分片时无缝回退后者。
4. **`stream_chunked_export_rows(...)`**：按顺序安全执行分片查询，支持失败单块重连（`max_chunk_retries=1`）、动态 `credential_provider` 续期及实时产出 `ChunkExecutionStats`（含 `total_chunks`, `completed_chunks`, `total_rows`, `fallback_reason`）供写入摘要工作表。

---

## 4. SQL 粒度候选捕获与防误导 (`policies.py`)

- **`ExportCandidateCaptureHook`**（配合 **`DefaultExportSqlCapturePolicy`**）：监听工具执行后记录历史查询 SQL，综合评分区分 `'probe' | 'aggregate' | 'detail' | 'unknown'`，防止把带聚合函数/超短试探 `LIMIT` 的 SQL 覆盖掉优质明细候选 SQL。
- **`GranularityAwareFastlaneGuard`**：当用户明确请求“明细/逐条/清单”（`detect_detail_intent`），而手头仅有聚合汇总表或空结果候选时阻止快车道直出，退回 LLM 重新生成明细 SQL；同样 **`ExcelHitlGranularityInspector`** 会在弹出确认框前拦截小规模聚合误触导出（`block_probe_sql` / `block_detail_mismatch`）。
