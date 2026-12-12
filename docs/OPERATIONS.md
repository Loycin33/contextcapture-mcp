# 0.2.0 · 运行与故障处理 / Operations

## 诊断与恢复

运行 `Diagnose.cmd` 或 `.\.venv\Scripts\python.exe -I -B -X utf8 diagnostics.py`。检查依赖、许可、SDK、Engine 文件与默认队列、磁盘、显卡及相关进程。退出码 1 表示存在待检查项，缺少解码器只影响需要解码的流程。进程列表含本机其他 Python 解释器，不能用它推断任务归属。输出含机器信息，请勿原样公开。

- `cc3_workflow_status` 传入 ID，保留默认的非精简模式。监控阶段查看 monitor.signal、diagnostics.last_queue、stale、进程及 GPU。monitoring 表示最近仍有更新。progress_stalled 表示进度百分比连续不变超过本地 stall_seconds（默认 1800，最少 60）。heartbeat_lost 表示私有引擎心跳异常。stale 表示记录本身已过期。阈值仅用于预警。
- 先对照 `cc3_native_status`、`cc3_engine_inspect` 与 `cc3_workflow_detail`。长阶段仍在运行时等待，或在 production 下请求 pause / cancel，直到安全边界再检查结果。不要强杀 Engine、修改队列数据库、删除运行目录或用新 ID 重发未决作业。
- 如遇不明受理状态，保留检查点，确认没有活动租约，使用 `cc3_recover` 核对原生身份。仅在确认失败且允许重试时调用 retry。环境待恢复时先检查队列和归属，再由操作者确认 engine_restore；恢复失败暂停新生产。放弃工作流也要先验证原生任务停止、原队列归位。
- dashboard 的 notices 为本地通知记录。调度结束时在 runtime/workflows/&lt;id&gt;/notification.json 写入最近一次完成、准备、失败、部分交付或阻断状态。dispatcher.log 达 5 MiB 后下次启动尝试轮换为 .log.1。worker 每次独立记录，任务日志与检查点不自动删除。保留证据后再离线归档，禁止在活动任务中清理。

## 错误码 / Errors

| Code | 原因与处理 / Action | 重试 |
|---|---|---|
| SDK_NOT_CONFIGURED / SDK_REJECTED | 核对 3.12 模块与 bin，运行 Configure.cmd | 修复后 |
| SDK_INCOMPATIBLE / LICENSE_UNAVAILABLE | 检查版本、位数与 Bentley 许可 | 修复后 |
| DEPENDENCY_VERSION / DEPENDENCY_MISSING | 在新目录重装锁定版本 | 修复后 |
| PATH_INVALID / INPUT_MISSING | 检查白名单、绝对路径、链接和目录 | 修复后 |
| OUTPUT_EXISTS / OUTPUT_RESERVED | 另选未使用且不重叠的输出目录 | 更换路径 |
| COMPUTE_NOT_AUTHORIZED / HANDOFF_NOT_AUTHORIZED | 核对完整参数并在本机审批 | 审批后 |
| BAD_PARAMS / MODE_DENIED / PROFILE_DENIED | 检查配置档、字段和模式 | 修正后 |
| IDEMPOTENCY_CONFLICT | 相同 ID 参数不同，先查原任务 | 禁止盲重发 |
| RESOURCE_LOW / DECODER_UNAVAILABLE | 检查内存、输出盘余量和解码器 | 修复后 |
| BAD_CRS / INCOMPLETE_GPS | 核对投影、影像定位及控制点 | 修复后 |
| NO_ISOLATED_ENGINE / QUEUE_CONFLICT | 核验专用队列心跳和占用 | 核验后 |
| INTENT_UNRESOLVED / ENGINE_RESTORE_UNVERIFIED | 人工核对原生身份与引擎归属 | 禁止自动重发 |

Run Diagnose.cmd locally. Inspect the last queue sample and its age before acting. Stalled progress is a warning. Confirm job identity and queue ownership before recovery. Pause and cancel wait for stage boundaries. Never kill a running Engine, edit queue databases or resubmit uncertain work. Back up checkpoints and redact diagnostic output before sharing.
