"""插件层轻量双语（zh/en）文案解析与 `PromptCatalog` 鸭子绑定辅助模块（零 `agent-runtime` 依赖）。"""

from __future__ import annotations

from typing import Any, Literal

PluginLocale = Literal["zh", "en"]

PLUGIN_MESSAGES: dict[PluginLocale, dict[str, str]] = {
    "zh": {
        # IM 过程卡（im/sink.py）
        "im.circuit_breaker_error": "处理因熔断机制已中止，请稍后重试。",
        "im.error_fallback": "处理异常",
        "im.header.error": "处理异常",
        "im.header.waiting_hitl": "等待操作确认",
        "im.header.running": "正在处理",
        "im.status.waiting_hitl": "⏸️ 已发起操作确认，请在下方审批卡片中点击确认或取消。",
        "im.status.running": "正在处理你的请求…",
        "im.status.summarizing": "信息已收集完毕，正在整理回复…",
        "im.status.understanding": "正在理解你的请求…",
        "im.step_fallback": "处理请求",
        # IM 飞书卡片（im/feishu.py）
        "feishu.step_fallback": "处理步骤",
        "feishu.assistant_title": "智能助手",
        "feishu.approval.header": "待确认操作",
        "feishu.approval.approve": "确认执行",
        "feishu.approval.reject": "取消",
        "feishu.approval.resolved_approve_header": "已确认",
        "feishu.approval.resolved_approve_status": "✅ 已确认，正在执行…",
        "feishu.approval.resolved_reject_header": "已取消",
        "feishu.approval.resolved_reject_status": "❌ 已取消，不会执行",
        "feishu.approval.superseded_header": "已失效",
        "feishu.approval.superseded_status": "⚠️ 这条请求已被新的同类请求取代，请查看最新的那张卡片。",
        # 异步任务交付卡（im/delivery.py）
        "delivery.header.queued": "后台任务已提交",
        "delivery.header.running": "后台任务执行中",
        "delivery.header.succeeded": "后台任务已完成",
        "delivery.header.failed": "后台任务失败",
        "delivery.header.cancelled": "后台任务已取消",
        "delivery.status.queued": "⏳ 任务已入队，正在等待执行…",
        "delivery.status.running": "🔄 正在执行后台任务…",
        "delivery.status.succeeded": "✅ 任务已完成，产物已生成。",
        "delivery.status.failed": "⚠️ 任务执行失败。",
        "delivery.status.cancelled": "❌ 任务已取消。",
        "delivery.stage_label": "当前阶段",
        "delivery.progress_label": "进度",
        "delivery.artifact_label": "交付产物",
        "delivery.download_label": "下载产物",
        "delivery.error_label": "失败原因",
        "delivery.task_id_label": "任务编号",
        "delivery.default_title": "异步任务",
        # 内容安全（safety/guard.py）
        "safety.refuse_message": "当前请求触发安全规范限制，请调整表述后重试。",
        # 网关配额（gateway/reconciler.py）
        "gateway.quota_exceeded": "当日对话配额已达上限（{count}/{limit}），请明日再试。",
        "gateway.quota_degraded": "配额超限（{count}/{limit}），已触发上下文窗口优雅降级",
        # HITL 通用（hitl_config.py / hitl_confirm.py / _hitl_flows.py）
        "hitl.custom_input_label": "其他补充或修改意见",
        "hitl.custom_input_placeholder": "若预设选项不符合需求，请直接输入调整要求",
        "hitl.consumed_msg": "无权操作该确认草案，或草案已在其他请求中被消费，请重新发起。",
        "hitl.expired_msg": "该确认草案已过期或已被处理，请重新发起请求以生成最新确认方案。",
        "hitl.max_revisions_msg": (
            "已达到最大修订轮次上限（{max_revisions} 轮），无法继续修订。"
            "请基于当前确认卡直接点击「确认」执行（勿再填写修改意见），或点击「取消」重新发起。"
        ),
        "hitl.cancel_msg": "已取消「{label}」操作，未提交任何后台任务{suffix}。",
        "hitl.cancel_remark": "（备注：{remark}）",
        "hitl.immediate_reply": "已按您确认的方案提交「{title}」后台任务，完成后将自动呈现在会话中。",
        "hitl.subagent_forbidden": (
            "子代理内禁止调用需人工确认的委派工具「{tool_name}」，请仅完成只读取证并返回主助手。"
        ),
        "hitl.revise_header": "[多轮 HITL 修订反馈] 当前为「{label}」第 {round_num} 轮确认后的修订请求。",
        "hitl.revise_public_args": "原草案公开参数：{args}",
        "hitl.revise_user_values": "用户表单修改项：{values}",
        "hitl.revise_custom_text": "用户自定义修改意见：{text}",
        "hitl.revise_footer": (
            "请结合上述意见调整参数/口径或大纲后，再次调用 {tool_name} 产出第 {next_round} 轮确认草案。"
        ),
        # 异步派发去重（dispatch.py）
        "dispatch.duplicate_hint": (
            "同一轮次内已派发过同类异步任务，请勿重复调用；请等待后台结果或向用户说明当前任务进度。"
        ),
        "dispatch.unfulfilled_promise": "检测到回复宣称已启动异步任务，但尚未调用 {tools}；请实际调用工具后再结束。",
        "dispatch.report_unfulfilled_promise": (
            "检测到回复宣称已启动报告任务，但尚未调用 {tools}；请实际调用工具后再结束。"
        ),
        # Excel HITL（excel/hitl.py）
        "excel.hitl.prompt_prefix": (
            "请确认以下 Excel 导出配置；如需调整时间范围、过滤条件或字段口径，可直接修改表单或在下方填写自定义意见："
        ),
        "excel.hitl.submit_label": "确认并开始导出",
        "excel.hitl.custom_input_label": "其他导出调整意见",
        "excel.hitl.custom_input_placeholder": "例如：仅导出近 7 天、按金额降序排列或补充部门列",
        "excel.hitl.revise_label": "按意见调整方案",
        "excel.hitl.revise_desc": "携带表单改动或自定义意见继续修订",
        "excel.hitl.cancel_label": "取消导出",
        "excel.hitl.cancel_desc": "终止本次导出且不创建任务",
        "excel.hitl.confirm_desc": "按当前配置立即异步生成 Excel",
        "excel.hitl.gran.detail": "逐条明细数据",
        "excel.hitl.gran.aggregate": "聚合汇总统计",
        "excel.hitl.gran.probe": "探查样本（建议核实）",
        "excel.hitl.field_title_label": "导出文件标题",
        "excel.hitl.field_title_placeholder": "请输入导出文件名标题",
        "excel.hitl.field_sheet_label": "工作表名称",
        "excel.hitl.field_sheet_placeholder": "默认：数据明细",
        "excel.hitl.field_columns_label": "导出字段列（按业务表头勾选）",
        "excel.hitl.default_title": "全量明细导出",
        "excel.hitl.default_sheet": "数据明细",
        "excel.hitl.scope_line": "- 导出范围：{scope}",
        "excel.hitl.sheet_note": "（预计自动分片为 {count} 个工作表）",
        "excel.hitl.real_total_line": "- 预估量级：真实总计约 {rows:,} 行{sheet_note}",
        "excel.hitl.est_rows_line": "- 预估量级：约 {rows:,} 行",
        "excel.hitl.exceeds_hard_max": (
            "- ⚠️ 注意：预计总行数已超过单次硬上限（{cap:,} 行），执行时将按上限截断或建议缩小筛选范围。"
        ),
        "excel.hitl.warning_max_rows": "- ⚠️ 注意：预计导出超过 {cap:,} 行，耗时可能较长。",
        "excel.hitl.gran_line": "- 数据粒度：{label}",
        "excel.hitl.warn_line": "- ⚠️ 注意：{text}",
        "excel.hitl.round_line": "- 当前修订轮次：第 {round_num} / {max_revisions} 轮",
        "excel.hitl.probe_hint": (
            "当前待导出 SQL 仅属于探查/计数或小样本窥探口径，不可作为 Excel 导出数据源。"
            "请先查询完整的目标数据集或明细表后再重新调用导出工具。"
        ),
        "excel.hitl.probe_warn": "当前候选 SQL 疑似探查口径，建议先通过自定义意见调整范围后再确认导出。",
        "excel.hitl.agg_hint": (
            "用户明确需要导出明细清单，但当前候选 SQL 为聚合汇总口径（含 GROUP BY / 聚合函数且行数较少）。"
            "请先切换至明细表或下钻数据空间查询逐条明细数据，再重新调用导出工具。"
        ),
        "excel.hitl.agg_warn_small": (
            "当前候选为聚合汇总口径且行数较少，与明细导出诉求可能存在差异，请核实后确认或修订。"
        ),
        "excel.hitl.agg_warn_large": (
            "检测到当前待导出数据为聚合汇总口径（非逐条原始明细）；"
            "如只需汇总结果可直接确认，如需逐条明细请填写修订意见。"
        ),
        "excel.hitl.immediate_reply": (
            "已按您确认的配置提交 Excel 导出任务「{title}」，完成后下载卡片将自动呈现在会话中。"
        ),
        # Report HITL & Executor（report/hitl.py / report/executor.py）
        "report.hitl.prompt_prefix": (
            "请确认以下深度报告规划大纲与参数；您可直接编辑章节大纲，或在下方填写自定义调整意见："
        ),
        "report.hitl.submit_label": "确认大纲并生成报告",
        "report.hitl.custom_input_label": "其他大纲或口径调整意见",
        "report.hitl.custom_input_placeholder": "例如：增加同比趋势章节、聚焦华东区域或精简为 3 节",
        "report.hitl.theme.formal": "正式公文风（formal-report）",
        "report.hitl.theme.business": "商务简报风（business-brief）",
        "report.hitl.theme.tech": "技术评审风（tech-spec）",
        "report.hitl.default_topic": "专项分析报告",
        "report.hitl.default_title_suffix": "专项报告",
        "report.hitl.default_outline": "1. 背景与核心目标\n2. 关键指标与事实依据\n3. 问题诊断与行动建议",
        "report.hitl.round_line": "- 当前修订轮次：第 {round_num} / {max_revisions} 轮",
        "report.hitl.field_title_label": "报告标题",
        "report.hitl.field_title_placeholder": "请输入报告标题",
        "report.hitl.field_topic_label": "分析对象与周期",
        "report.hitl.field_topic_placeholder": "请输入分析主题、范围与时间周期",
        "report.hitl.field_outline_label": "章节大纲（可直接编辑，确认后严格按此大纲生成）",
        "report.hitl.field_outline_placeholder": "每行一个章节标题",
        "report.hitl.field_theme_label": "排版主题",
        "report.hitl.field_format_label": "产出格式",
        "report.hitl.format_md": "Markdown（含图表）",
        "report.hitl.format_pdf": "PDF 分页报告",
        "report.hitl.confirm_desc": "锁定大纲并直接启动异步报告生成",
        "report.hitl.revise_label": "按意见修订大纲",
        "report.hitl.revise_desc": "携带编辑结果或自定义意见继续完善大纲",
        "report.hitl.cancel_label": "取消生成",
        "report.hitl.cancel_desc": "取消本次报告任务",
        "report.hitl.immediate_reply": (
            "已按您确认的大纲提交深度报告任务「{title}」，完成后报告卡片将自动呈现在会话中。"
        ),
        "report.exec.cancelled": "深度报告任务已被取消",
        "report.exec.empty_llm": "深度报告 {stage} 阶段模型返回空响应",
        "report.exec.default_topic": "专项分析报告",
        "report.exec.default_title_suffix": "专项报告",
        "report.exec.plan_locked": "已采用确认大纲，跳过大纲规划直奔《{title}》证据采集",
        "report.exec.plan_running": "正在规划《{title}》分析提纲",
        "report.exec.plan_sys": "你是严谨的商业与技术研究专家，请给出简洁的3节Markdown报告提纲。",
        "report.exec.plan_user": "专题：{topic}",
        "report.exec.fallback_outline": "1. 背景与核心目标\n2. 关键指标与事实依据\n3. 结论与行动建议",
        "report.exec.gather_running": "正在采集并整合多维分析证据",
        "report.exec.default_evidence": "围绕「{topic}」的核查上下文与既定事实。",
        "report.exec.draft_running": "正在撰写正文并合成可视化图表",
        "report.exec.draft_sys": "基于大纲与事实证据撰写专业 Markdown 报告；严禁编造未提供的数值。",
        "report.exec.draft_user": "标题：{title}\n提纲：\n{outline}\n\n事实证据：\n{evidence}",
        "report.exec.fallback_draft": "# {title}\n\n## 一、规划大纲\n{outline}\n\n## 二、事实证据\n{evidence}\n",
        "report.exec.validate_running": "正在校验图表/结构图安全性并封装交付物",
        "report.exec.pdf_fallback_reason": "未配置 PDF 渲染客户端，已自动降级为 Markdown",
        "report.fast_route_title": "{topic}专项报告",
        "report.fast_route_reply": "已为您发起异步深度专项报告生成任务，完成后卡片将自动呈现在对话中。",
    },
    "en": {
        # IM process card (im/sink.py)
        "im.circuit_breaker_error": "Processing stopped by circuit breaker. Please try again later.",
        "im.error_fallback": "Processing error",
        "im.header.error": "Error",
        "im.header.waiting_hitl": "Waiting for confirmation",
        "im.header.running": "Processing",
        "im.status.waiting_hitl": "⏸️ Action confirmation requested. Please approve or cancel in the card below.",
        "im.status.running": "Processing your request…",
        "im.status.summarizing": "Information gathered. Preparing the reply…",
        "im.status.understanding": "Understanding your request…",
        "im.step_fallback": "Process request",
        # IM Feishu cards (im/feishu.py)
        "feishu.step_fallback": "Step",
        "feishu.assistant_title": "Assistant",
        "feishu.approval.header": "Action required",
        "feishu.approval.approve": "Confirm",
        "feishu.approval.reject": "Cancel",
        "feishu.approval.resolved_approve_header": "Confirmed",
        "feishu.approval.resolved_approve_status": "✅ Confirmed. Executing…",
        "feishu.approval.resolved_reject_header": "Cancelled",
        "feishu.approval.resolved_reject_status": "❌ Cancelled. No action taken.",
        "feishu.approval.superseded_header": "Superseded",
        "feishu.approval.superseded_status": (
            "⚠️ This request was superseded by a newer one. Please check the latest card."
        ),
        # Async task delivery card (im/delivery.py)
        "delivery.header.queued": "Background task queued",
        "delivery.header.running": "Background task running",
        "delivery.header.succeeded": "Background task completed",
        "delivery.header.failed": "Background task failed",
        "delivery.header.cancelled": "Background task cancelled",
        "delivery.status.queued": "⏳ Task queued and waiting to start…",
        "delivery.status.running": "🔄 Background task is running…",
        "delivery.status.succeeded": "✅ Task completed and artifact is ready.",
        "delivery.status.failed": "⚠️ Background task failed.",
        "delivery.status.cancelled": "❌ Background task was cancelled.",
        "delivery.stage_label": "Stage",
        "delivery.progress_label": "Progress",
        "delivery.artifact_label": "Artifact",
        "delivery.download_label": "Download artifact",
        "delivery.error_label": "Error",
        "delivery.task_id_label": "Task ID",
        "delivery.default_title": "Async task",
        # Content safety (safety/guard.py)
        "safety.refuse_message": "Your request was blocked by safety policies. Please revise and try again.",
        # Gateway quota (gateway/reconciler.py)
        "gateway.quota_exceeded": "Daily conversation quota reached ({count}/{limit}). Please try again tomorrow.",
        "gateway.quota_degraded": "Quota exceeded ({count}/{limit}); context window gracefully downgraded.",
        # HITL general (hitl_config.py / hitl_confirm.py / _hitl_flows.py)
        "hitl.custom_input_label": "Additional notes or revisions",
        "hitl.custom_input_placeholder": "Enter custom adjustments if the preset options do not fit.",
        "hitl.consumed_msg": (
            "You are not authorized to act on this draft, or it has already been consumed. Please start again."
        ),
        "hitl.expired_msg": (
            "This confirmation draft has expired or was already processed. Please submit a new request."
        ),
        "hitl.max_revisions_msg": (
            "Maximum revision limit reached ({max_revisions}). "
            "Please click Confirm without extra edits to proceed, or click Cancel to start over."
        ),
        "hitl.cancel_msg": 'Cancelled "{label}". No background task was submitted{suffix}.',
        "hitl.cancel_remark": " (note: {remark})",
        "hitl.immediate_reply": (
            'Submitted background task "{title}" with your confirmed plan. The result card will appear when ready.'
        ),
        "hitl.subagent_forbidden": (
            'Subagents cannot invoke HITL-gated tool "{tool_name}". '
            "Complete read-only research and return to the parent agent."
        ),
        "hitl.revise_header": '[Multi-round HITL revision] Revision requested after round {round_num} for "{label}".',
        "hitl.revise_public_args": "Previous draft args: {args}",
        "hitl.revise_user_values": "Updated form values: {values}",
        "hitl.revise_custom_text": "Custom feedback: {text}",
        "hitl.revise_footer": (
            "Adjust parameters/outline accordingly and invoke {tool_name} again to create round {next_round} draft."
        ),
        # Async dispatch deduplication (dispatch.py)
        "dispatch.duplicate_hint": (
            "An async task of this kind has already been dispatched in this turn. Do not invoke it again."
        ),
        "dispatch.unfulfilled_promise": (
            "Reply claims an async task was started, but {tools} has not been called yet. "
            "Please call the tool before finishing."
        ),
        "dispatch.report_unfulfilled_promise": (
            "Reply claims a report task was started, but {tools} has not been called yet. "
            "Please call the tool before finishing."
        ),
        # Excel HITL (excel/hitl.py)
        "excel.hitl.prompt_prefix": (
            "Please confirm the Excel export settings below. Edit the form or add custom feedback below:"
        ),
        "excel.hitl.submit_label": "Confirm & Export",
        "excel.hitl.custom_input_label": "Additional export notes",
        "excel.hitl.custom_input_placeholder": (
            "e.g., last 7 days only, sort by amount descending, or add department column"
        ),
        "excel.hitl.revise_label": "Revise plan",
        "excel.hitl.revise_desc": "Revise export settings using form edits or custom feedback",
        "excel.hitl.cancel_label": "Cancel export",
        "excel.hitl.cancel_desc": "Abort this export without creating a task",
        "excel.hitl.confirm_desc": "Start async Excel generation with current settings",
        "excel.hitl.gran.detail": "Row-level detail",
        "excel.hitl.gran.aggregate": "Aggregated summary",
        "excel.hitl.gran.probe": "Probe sample (verify before exporting)",
        "excel.hitl.field_title_label": "Export file title",
        "excel.hitl.field_title_placeholder": "Enter export file title",
        "excel.hitl.field_sheet_label": "Sheet name",
        "excel.hitl.field_sheet_placeholder": "Default: Data",
        "excel.hitl.field_columns_label": "Columns to export",
        "excel.hitl.default_title": "Full Detail Export",
        "excel.hitl.default_sheet": "Data",
        "excel.hitl.scope_line": "- Scope: {scope}",
        "excel.hitl.sheet_note": " (auto-split into ~{count} sheets)",
        "excel.hitl.real_total_line": "- Estimated size: ~{rows:,} total rows{sheet_note}",
        "excel.hitl.est_rows_line": "- Estimated size: ~{rows:,} rows",
        "excel.hitl.exceeds_hard_max": (
            "- ⚠️ Note: Estimated rows exceed the hard cap ({cap:,} rows). Consider narrowing filters."
        ),
        "excel.hitl.warning_max_rows": "- ⚠️ Note: Export exceeds {cap:,} rows and may take longer.",
        "excel.hitl.gran_line": "- Granularity: {label}",
        "excel.hitl.warn_line": "- ⚠️ Note: {text}",
        "excel.hitl.round_line": "- Revision round: {round_num} / {max_revisions}",
        "excel.hitl.probe_hint": (
            "The candidate SQL looks like a probe/count sample query and cannot be exported. "
            "Query the full target dataset first."
        ),
        "excel.hitl.probe_warn": (
            "Candidate SQL appears to be a probe query. Adjust the scope before confirming export."
        ),
        "excel.hitl.agg_hint": (
            "Detail rows were requested, but the candidate SQL is a small aggregate query. "
            "Query the underlying detail table first."
        ),
        "excel.hitl.agg_warn_small": (
            "Candidate SQL is a small aggregate query and may not match a detail export request. Please review."
        ),
        "excel.hitl.agg_warn_large": (
            "Candidate SQL is aggregated rather than row-level detail. "
            "Confirm if summary is intended, or revise for detail rows."
        ),
        "excel.hitl.immediate_reply": (
            'Submitted Excel export task "{title}" with your confirmed settings. '
            "The download card will appear when ready."
        ),
        # Report HITL & Executor (report/hitl.py / report/executor.py)
        "report.hitl.prompt_prefix": (
            "Please confirm the deep report outline and options below. Edit the outline or add custom feedback:"
        ),
        "report.hitl.submit_label": "Confirm & Generate Report",
        "report.hitl.custom_input_label": "Additional outline or scope notes",
        "report.hitl.custom_input_placeholder": ("e.g., add YoY trend section, focus on APAC, or keep to 3 sections"),
        "report.hitl.theme.formal": "Formal Report (formal-report)",
        "report.hitl.theme.business": "Business Brief (business-brief)",
        "report.hitl.theme.tech": "Technical Spec (tech-spec)",
        "report.hitl.default_topic": "Deep Analysis Report",
        "report.hitl.default_title_suffix": " Report",
        "report.hitl.default_outline": (
            "1. Background & Objectives\n2. Key Metrics & Evidence\n3. Findings & Recommendations"
        ),
        "report.hitl.round_line": "- Revision round: {round_num} / {max_revisions}",
        "report.hitl.field_title_label": "Report title",
        "report.hitl.field_title_placeholder": "Enter report title",
        "report.hitl.field_topic_label": "Topic & period",
        "report.hitl.field_topic_placeholder": "Enter topic, scope, and time period",
        "report.hitl.field_outline_label": "Outline (editable; strictly followed once confirmed)",
        "report.hitl.field_outline_placeholder": "One section heading per line",
        "report.hitl.field_theme_label": "Theme",
        "report.hitl.field_format_label": "Output format",
        "report.hitl.format_md": "Markdown (with charts)",
        "report.hitl.format_pdf": "PDF paginated report",
        "report.hitl.confirm_desc": "Lock outline and start async report generation",
        "report.hitl.revise_label": "Revise outline",
        "report.hitl.revise_desc": "Update outline with edits or custom feedback",
        "report.hitl.cancel_label": "Cancel",
        "report.hitl.cancel_desc": "Cancel this report task",
        "report.hitl.immediate_reply": (
            'Submitted deep report task "{title}" with your confirmed outline. The report card will appear when ready.'
        ),
        "report.exec.cancelled": "Deep report task was cancelled",
        "report.exec.empty_llm": "Deep report {stage} stage returned an empty LLM response",
        "report.exec.default_topic": "Deep Analysis Report",
        "report.exec.default_title_suffix": " Report",
        "report.exec.plan_locked": 'Using confirmed outline; skipping planning for "{title}"',
        "report.exec.plan_running": 'Planning outline for "{title}"',
        "report.exec.plan_sys": (
            "You are a rigorous business and technical analyst. Produce a concise 3-section Markdown report outline."
        ),
        "report.exec.plan_user": "Topic: {topic}",
        "report.exec.fallback_outline": (
            "1. Background & Objectives\n2. Key Metrics & Evidence\n3. Findings & Recommendations"
        ),
        "report.exec.gather_running": "Gathering and consolidating supporting evidence",
        "report.exec.default_evidence": 'Verified context and facts for "{topic}".',
        "report.exec.draft_running": "Drafting report body and generating visualizations",
        "report.exec.draft_sys": (
            "Write a clear Markdown report strictly grounded in the outline and evidence; never fabricate numbers."
        ),
        "report.exec.draft_user": "Title: {title}\nOutline:\n{outline}\n\nEvidence:\n{evidence}",
        "report.exec.fallback_draft": "# {title}\n\n## 1. Outline\n{outline}\n\n## 2. Evidence\n{evidence}\n",
        "report.exec.validate_running": "Validating chart/diagram safety and packaging artifact",
        "report.exec.pdf_fallback_reason": "PDF rendering client not configured; fell back to Markdown",
        "report.fast_route_title": "{topic} Report",
        "report.fast_route_reply": (
            "Started an asynchronous deep report task for you. "
            "The result card will appear in this conversation when ready."
        ),
    },
}


def resolve_plugin_locale(
    locale_or_catalog: Any = None,
    *,
    default: PluginLocale = "zh",
) -> PluginLocale:
    """将语种字符串、`PromptCatalog`、`LocaleProfile` 或 `AgentKitProfile` 解析为 `"zh"` 或 `"en"`。

    参数:
        locale_or_catalog: 可传入语种代码字符串，或任意携带 `.locale` / `.prompt_catalog` /
            `.locale_profile` 属性的配置对象。
        default: 无法识别或未传入时的回退语种（插件层默认 `"zh"` 以保持 `1.x` 向后兼容）。

    返回:
        规范化后的 `"zh"` 或 `"en"` 语种标识。
    """
    if locale_or_catalog is None:
        return default
    if isinstance(locale_or_catalog, str):
        norm = locale_or_catalog.strip().lower()
        if norm.startswith("en"):
            return "en"
        if norm.startswith("zh"):
            return "zh"
        return default
    raw_locale = getattr(locale_or_catalog, "locale", None)
    if isinstance(raw_locale, str) and raw_locale.strip():
        return resolve_plugin_locale(raw_locale, default=default)
    prompt_catalog = getattr(locale_or_catalog, "prompt_catalog", None)
    if prompt_catalog is not None:
        return resolve_plugin_locale(prompt_catalog, default=default)
    locale_profile = getattr(locale_or_catalog, "locale_profile", None)
    if locale_profile is not None:
        return resolve_plugin_locale(locale_profile, default=default)
    return default


def extract_explicit_locale(locale_or_catalog: Any) -> PluginLocale | None:
    """若调用方显式传入语种/目录对象则返回解析结果，未传（`None`）时返回 `None`。"""
    if locale_or_catalog is None:
        return None
    return resolve_plugin_locale(locale_or_catalog, default="zh")


def get_plugin_message(
    key: str,
    locale: PluginLocale | str | None = "zh",
    **kwargs: Any,
) -> str:
    """按语种键读取插件默认文案并执行可选占位符格式化。"""
    eff_locale = resolve_plugin_locale(locale, default="zh")
    table = PLUGIN_MESSAGES[eff_locale]
    template = table.get(key) or PLUGIN_MESSAGES["zh"][key]
    if kwargs:
        return template.format(**kwargs)
    return template


def resolve_app_locale(app: Any) -> PluginLocale | None:
    """从 `AgentRuntimeApp` 推断宿主显式语种；默认未配置时返回 `None` 以保留 `1.x` 中文默认。

    优先级：
    1. 公开 `app.profile` 或兼容回退 `app._profile`（非 `None` 时解析）；
    2. 公开 `app.prompt_catalog`：仅当其不是 `agent_core` 的 `DEFAULT_PROMPT_CATALOG` 单例时才采纳，
       避免存量无显式语种配置的 `AgentRuntimeApp(llm=...)` 被默认英文目录意外覆写。
    """
    profile = getattr(app, "profile", None)
    if profile is None:
        profile = getattr(app, "_profile", None)
    if profile is not None:
        return resolve_plugin_locale(profile, default="zh")

    catalog = getattr(app, "prompt_catalog", None)
    if catalog is None:
        return None
    try:
        from tidaltolabs.agent_core.prompts import DEFAULT_PROMPT_CATALOG
    except Exception:
        return resolve_plugin_locale(catalog, default="zh")
    if catalog is DEFAULT_PROMPT_CATALOG:
        return None
    return resolve_plugin_locale(catalog, default="zh")


__all__ = [
    "PLUGIN_MESSAGES",
    "PluginLocale",
    "extract_explicit_locale",
    "get_plugin_message",
    "resolve_app_locale",
    "resolve_plugin_locale",
]
