# CC-mcp

**简体中文** · [English](README.en.md) · [下载 Windows 版](https://github.com/Loycin33/CC-mcp/releases/latest) · [42 个工具](TOOLS.md) · [MIT](LICENSE)

通过本机 stdio MCP 服务调用 Bentley iTwin Capture Modeler Flex 26.x。适用于 Windows x64。无需安装桌面前端、配置大模型或启动 HTTP 服务。

提供 42 个 `cc3_*` 工具，覆盖 SDK 探测、工程创建与归档、影像检查、空三、重建、导出、坐标转换、队列管理和成果复核。客户端可用 `tools/list` 查看完整参数定义。

## Windows 快速安装

1. 安装 **Python 3.10 x64**，包含 Python Launcher 和 pip。打开 PowerShell，输入 `py -3.10 -V` 确认版本。首次安装需要联网下载依赖。
2. 在 [Releases](https://github.com/Loycin33/CC-mcp/releases/latest) 下载 `CC-mcp-0.1.1-windows-x64.zip`。在下载目录执行 `Get-FileHash .\CC-mcp-0.1.1-windows-x64.zip -Algorithm SHA256`，核对发布页摘要后，完整解压到本机可写的固定目录。
3. 双击 **Install.cmd**。看到 `CC-mcp 0.1.1 - 42 tools` 和 `Installed` 后，打开生成的 `config/mcp.local.json`，将其中的 `cc-mcp` 条目合并到客户端的 `mcpServers`，保留其他服务。安装器不会修改全局设置。
4. 如需工程操作，双击 **Configure.cmd**，依次输入可信的 SDK Python、Modeler bin 目录和可选的 osgconv.exe 绝对路径。回车可跳过。向导保留已有配置，修改时请编辑对应的本地 JSON，再运行向导复查。
5. 重启客户端，先发送下面的请求。预期返回版本号和 42 个工具名，无需 Bentley 许可。

> 请只调用 cc3_capabilities，列出当前版本和工具数量。不要提交任务或切换引擎。

首次接入建议使用空目录和测试数据。客户端可能把工具返回的工程路径、坐标等内容发送给模型提供方，请按项目保密要求选择客户端。

## 手动安装与测试

将仓库放在本地可写目录。在仓库根目录打开 PowerShell，使用 64 位 Python 3.10 创建服务环境。

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -I -B cc_mcp.py cc3_capabilities
```

最后一条命令列出工具和验证范围，无需 Bentley SDK。运行测试时使用独立的开发副本，避免接触生产任务。

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -B -m pytest -q
```

## 连接 Bentley

自行安装并许可 Bentley 软件。本仓库不分发 SDK、Engine、解码器或样片。

1. 复制 [SDK 模板](config/sdk.example.json) 为 `config/sdk.local.json`。将 `python` 指向能导入 `itwincapturemodelerflex` 的 64 位 Python 3.12 解释器，`bin` 指向 Modeler 的 bin 目录。使用绝对路径，JSON 中推荐用正斜杠。此解释器与服务环境分开。
2. 需要 OSGB 审计时，复制 [解码器模板](config/viewer.example.json) 为 `config/viewer.local.json`，将 `osgconv` 设为可执行文件绝对路径。
3. 执行以下只读探测，查看 `compatible`、`license` 和驱动列表。驱动注册情况不能证明实际导出成功。

```powershell
.\.venv\Scripts\python.exe -I -B cc_mcp.py cc3_sdk_catalog
```

## MCP 客户端

按 [配置示例](config/mcp.example.json) 将解释器和脚本改为本机绝对路径，合并到客户端的 stdio 配置。先调用 `cc3_capabilities` 和 `cc3_project_list` 验证连接。服务启动时会检查本仓库未完成任务并可能唤醒调度器。

| 用途 | 工具示例 |
| --- | --- |
| 影像与坐标 | `cc3_survey`、`cc3_describe_crs`、`cc3_transform_xy` |
| 工程管理 | `cc3_project_create`、`cc3_project_edit`、`cc3_project_archive` |
| 生产与进度 | `cc3_workflow_submit`、`cc3_workflow_status`、`cc3_queue_list` |
| 成果检查 | `cc3_quality_detail`、`cc3_artifact_verify` |

## 生产边界

仅连接可信本机客户端。工具可写工程、提交计算和控制 Engine。不要将服务直接暴露到网络。不要在多个实例中同时接管同一 Engine。

输入目录须位于本仓库 `data/` 下，输出指定 `outputs/` 下全新独占目录。运行状态、审批和本地工程存放在 `runtime/`。不要从其他安装复制运行队列。示例请求可保存到 `request.local.json`，将路径改成实际目录。

```json
{
  "request_id": "demo-flight-001",
  "image_dir": "C:/CC-mcp/data/flight/images",
  "output_dir": "C:/CC-mcp/outputs/flight-001",
  "mode": "prepare",
  "engine_policy": "external"
}
```

使用 `.\.venv\Scripts\python.exe support.py review request.local.json` 校验参数。此命令不会提交任务。确认参数后才将请求交给 `cc3_workflow_submit`。重试同一请求时保留原 ID，新任务使用新 ID 和输出目录。

省略 `mode` 时默认值为 `full`，可能启动真实计算。默认 `external` 由操作者管理引擎。完整生产如需 `approved_idle_handoff`，先核实引擎归属和空闲状态，再运行 `support.py approve request.local.json --request-id <请求ID>` 完成精确本机审批。审批本身不提交任务。暂停和取消在阶段边界生效。

OSGB 支持网格、纹理、覆盖范围及有参考系时的水平坐标检查。其他格式的核查范围见 `cc3_capabilities`。绝对测量精度和高程基准仍需独立复核。

## 常见问题与升级

| 现象 | 处理方法 |
| --- | --- |
| 找不到 py 或版本不匹配 | 安装 Python 3.10 x64 和 Python Launcher，重新打开命令行。 |
| 安装依赖失败 | 检查包索引网络连接、磁盘空间和写权限，再运行 Install.cmd。 |
| SDK_NOT_CONFIGURED 或 SDK_REJECTED | 确认使用 SDK 对应的 Python 3.12 x64，检查 bin、模块和许可，再运行 Configure.cmd。 |
| 客户端找不到服务 | 核对生成配置的绝对路径及客户端配置格式。移动目录后请重新安装。 |

升级前确认任务结束且引擎已归位，关闭旧客户端连接，保留原安装和成果。解压到新目录重新安装，核对 SDK 设置，再替换客户端中的服务条目。回退时切回原配置。卸载时先移除客户端条目并备份输入、工程、运行状态和成果，再自行清理目录。

## 许可与反馈

本项目使用 [MIT 许可证](LICENSE)。Bentley 软件及第三方组件遵循各自许可。本项目由社区独立维护。请在 [Issues](https://github.com/Loycin33/CC-mcp/issues) 提交脱敏后的版本、复现步骤和错误码。

## 提交前检查

仅提交源码、测试、说明和配置模板。本地配置、任务数据和成果已通过 .gitignore 排除。分享日志或工具返回值前请移除机器路径、工程名及位置数据。
