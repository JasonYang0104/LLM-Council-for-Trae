# B2 任务卡：只读 stats 子命令

- 日期：2026-12-17
- 上游：`docs/lct-track-b-execution-architecture-20260613.md`、`docs/lct-debate-stats-architecture-20260611.md` §2、ADR-0003
- 范围：只读聚合。不包含主动 benchmark、合成总分、往 run 目录写回、改 ranking parse、改单次 HTML。

## 目标

新增 `llm-council-for-trae stats`：扫描 artifact store 的 terminal manifest，按评审员重算位次、剔除自评、输出同侪偏好与可靠性报告。零模型调用。

## 命令

```
llm-council-for-trae stats [--store DIR] [--run-id ID ...] [--output DIR] [--json] [--html] [--sort n|mean_normalized|mean_position|top1_rate]
```

- `--store` 默认 `.llm-council-for-trae/runs`
- 报告写到 `--output`（默认 cwd）：始终写 `stats-report.md`；`--json` / `--html` 可选
- `--output` 不得落在 run store 内

## 数据契约

- 只读 `manifest.json`，不读 stage 文件
- 不用 `metadata.aggregate_rankings`（无评审者归属，无法剔自评）
- 纳入：status ∈ {ok, degraded_ok} 且 `label_to_model` 与 stage2 可解析
- 排除的 run 进附录（run_id + 原因），命令不因此失败
- `runtime_backend` 如实透传，不做推断

## 红线

- 免责声明：「同侪偏好统计，非客观能力评测；受题目分布、position bias、文风识别偏差与样本量影响」
- n < 5 标「样本不足」
- 禁止合成总分、禁止「第一名 / 最强」
- 默认按 n 降序；`--sort` 才按指标排
- 单次 council HTML 不引用 stats
