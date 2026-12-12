# 0.2.0 · 验证记录 / Validation

2026-12-12，Windows 11 Pro x64 build 26300，Intel Family 6 Model 165，约 64 GiB RAM，GeForce RTX 5060 Ti，准备测试所在卷约 234 GiB。服务 Python 3.10.6，SDK Python 3.12.8，Modeler Flex 26.0.3.3640，许可检查有效，未核验商业授权类型。Bellus CC0 航测数据，122 张 4048 × 3048 的 GPS 影像。输入与输出位于独立目录，未分发数据或商业软件。

| 阶段 | 0.2.0 候选代码真实 SDK | 旧版共享内核历史生产记录 |
|---|---:|---:|
| 影像检查 | 37.41 s | 约 37 s |
| 导入到核验 | 3.71 s | 约 5 s |
| 空三提交到质检 | 未启动 | 约 223 s |
| 重建布局及生产准备 | 未启动 | 约 17 s |
| 原生重建与 OSGB 导出合并阶段 | 未启动 | 约 2302 s |
| 成果审计 | 未启动 | 约 200 s |
| 总计 | 52.36 s（PREFLIGHT 至 PREPARED） | 2843.65 s |

本次在干净目录只指定 request_id、image_dir、output_dir。配置外部输入输出根，默认 prepare，122 张导入通过，原生 AT 与 OSGB 为空，未建立生产任务，收到 PREPARED 本地通知。可用相同规模的合法影像、全新请求和目录复测，通过 workflow_detail 的 events 对比阶段时间。计时为一次观测，非性能承诺。

右栏为拆分前 GeoAgent 1.0.0 的 Bellus 记录，使用同一 SDK 版本，工作卷约 931 GiB。原生重建与导出没有可独立复核的分段耗时。旧版生产曾验证客户端断开后重连。新版暂停、取消、失败、重试与恢复仅做隔离测试，未在真实生产中注入故障。未验证绝对精度、垂直基准或其他机器。

Only preparation was measured on this release candidate. The right-hand column is historical and does not validate end-to-end production on this version. Failure and recovery tests use simulated native boundaries.
