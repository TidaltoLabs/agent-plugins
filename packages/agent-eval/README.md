# tidaltolabs-agent-eval

面向 TidaltoLabs Agent 的独立黄金评测积木包（零 `agent-runtime` 硬依赖）：

- **黄金多轮与单轮执行器**：`GoldenEvalRunner`、`RemoteSseEvalRunner`、`AsyncMultiTurnEvalRunner`、`InProcessRuntimeEvalTransport`、`RemoteHttpSseEvalTransport`
- **双通道规则判定引擎**：`EvalRuleEngine`（区分硬断言失败与 `LEXICAL:` 软措辞漂移）
- **LLM 裁判员**：`LlmReplyJudge`、`make_agent_llm_judge_call`
- **基线对比与回归检查**：`build_eval_baseline`、`diff_eval_baselines`、`render_baseline_diff_markdown`
- **AST 分支覆盖率门禁与边界守卫**：`CoverageGuard`、`scan_branch_calls_ast`、`KernelBoundaryGuard`
- **产物校验器**：`MarkdownReportValidator`、`PreviewHtmlValidator`、`XlsxArtifactValidator`、`PdfArtifactValidator`
