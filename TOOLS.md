# CC-mcp 0.2 · 工具与参数 / Tools and arguments

[发布页 / Releases](https://github.com/Loycin33/contextcapture-mcp/releases/latest) · [使用说明](README.md)

先调用 capabilities → survey → workflow_submit → workflow_status → quality_detail。生产前必须审批。示例中的 ID、路径、版本号须替换成真实值，示例只展示参数，切勿整批执行。

Minimum profile and example arguments. Replace placeholders before use. Never execute this table as a batch. Full schemas are available via tools/list.

| Tool | Profile | Example arguments | Purpose |
| --- | --- | --- | --- |
| `cc3_artifact_verify` | readonly | `{"id":"00000000000000000000000000000000"}` | [查询] Recheck the current output inventory and OSGB bytes against the delivery and mesh cache. Read-only. |
| `cc3_block` | production | `{"id":"00000000000000000000000000000000"}` | [写入工程] Manual isolated project operation with no new job submission: create_block |
| `cc3_capabilities` | readonly | `{}` | [查询] Report implemented tools, recovery granularity and verification scope. |
| `cc3_dashboard` | readonly | `{}` | [查询] Read local workspace datasets, queue, hardware and notification summaries. |
| `cc3_describe_crs` | readonly | `{"srs":"EPSG:4490"}` | [查询] Resolve a local EPSG definition and axis units offline. |
| `cc3_driver_options` | readonly | `{"driver":"OSGB"}` | [查询] Discover typed production options. Optionally validate a candidate without submitting. |
| `cc3_engine_inspect` | readonly | `{"id":"00000000000000000000000000000000"}` | [查询] Inspect the default and private Engine queues. |
| `cc3_engine_restore` | production | `{"id":"00000000000000000000000000000000"}` | [控制引擎，需确认] Gracefully release an idle Engine lease and check the original heartbeat. |
| `cc3_engine_start` | production | `{"id":"00000000000000000000000000000000"}` | [控制引擎，需确认] Start a private Engine only for an idle external workflow and only with no existing Engine. |
| `cc3_hardware` | readonly | `{}` | [查询] Read current CPU, GPU, VRAM, system RAM and disk telemetry. |
| `cc3_health` | prepare | `{}` | [本地准备或记录] Check software, license, default queue, hardware, decoder and temporary read/write access. |
| `cc3_import` | production | `{"id":"00000000000000000000000000000000"}` | [写入工程] Manual isolated project operation with no new job submission: import_photos |
| `cc3_layout` | production | `{"id":"00000000000000000000000000000000"}` | [写入工程] Manual isolated project operation with no new job submission: layout |
| `cc3_native_status` | readonly | `{"id":"00000000000000000000000000000000"}` | [查询] Reopen a workflow and read native jobs and queue health. |
| `cc3_project_archive` | production | `{"project_id":"00000000000000000000000000000000","revision":1}` | [写入工程] Snapshot a revision and its source checksums. External images and point clouds are not embedded. |
| `cc3_project_copy` | production | `{"request_id":"demo001","project_id":"00000000000000000000000000000000","revision":1}` | [写入工程] Create an independent input project from a managed revision in a new private folder. |
| `cc3_project_create` | production | `{"request_id":"demo001","name":"Demo"}` | [写入工程] Create and save an isolated CCMX. Photo paths are relative to data. No Engine or AT submission. |
| `cc3_project_edit` | production | `{"request_id":"demo001","project_id":"00000000000000000000000000000000","revision":1,"name":"Revised"}` | [写入工程] Save a new immutable revision. If supplied, blocks replaces the complete input block list. |
| `cc3_project_history` | readonly | `{"project_id":"00000000000000000000000000000000"}` | [查询] Read revision history without opening the native project. |
| `cc3_project_info` | readonly | `{"project_id":"00000000000000000000000000000000"}` | [查询] Reopen a managed CCMX by ID, optionally request the source recipe and details. |
| `cc3_project_list` | readonly | `{}` | [查询] List managed SDK input projects. Workflow projects remain separate. |
| `cc3_project_restore` | production | `{"archive_id":"00000000000000000000000000000000","request_id":"demo001"}` | [写入工程] Restore a local archive into a new project after verifying external sources. Never overwrite. |
| `cc3_quality_detail` | readonly | `{"id":"00000000000000000000000000000000","section":"images"}` | [查询] Read paginated image, AT or model observations, including local coordinates. No recomputation. |
| `cc3_quality_report` | production | `{"id":"00000000000000000000000000000000"}` | [写入工程] Manual isolated project operation with no new job submission: at_report |
| `cc3_queue_list` | readonly | `{}` | [查询] Page through unresolved environment, active, queued, waiting and paused workflows. |
| `cc3_reconstruct` | production | `{"id":"00000000000000000000000000000000"}` | [写入工程] Manual isolated project operation with no new job submission: create_reconstruction |
| `cc3_record_usage` | prepare | `{"receipt":"demo001","input_tokens":100,"output_tokens":25}` | [本地准备或记录] Record actual client token counts once per client-supplied receipt. |
| `cc3_recover` | production | `{"id":"00000000000000000000000000000000"}` | [计算或调度，需确认] Manual isolated project operation with no new job submission: recover |
| `cc3_retry` | production | `{"id":"00000000000000000000000000000000","stage":"at"}` | [计算或调度，需确认] Request the single explicit retry of a failed native job. osgb is the export stage. |
| `cc3_sdk_catalog` | readonly | `{}` | [查询] Inspect the local SDK runtime, license, registered drivers and optional API inventory. No production. |
| `cc3_submit_at` | production | `{"id":"00000000000000000000000000000000"}` | [计算或调度，需确认] Continue a waiting workflow from the validated AT stage through the supervisor. |
| `cc3_submit_osgb` | production | `{"id":"00000000000000000000000000000000"}` | [计算或调度，需确认] Continue a waiting workflow from the validated export stage through the supervisor. |
| `cc3_survey` | prepare | `{"image_dir":"C:/CC-mcp/data/demo"}` | [本地准备或记录] Inspect local images, EXIF and overlap. Save an independent local survey report. |
| `cc3_transform_xy` | readonly | `{"source":"EPSG:4326","target":"EPSG:32617","points":[[-81,42]]}` | [查询] Transform horizontal XY pairs with offline PROJ. No height transformations. |
| `cc3_usage` | readonly | `{}` | [查询] Read measured tool calls, durations and reported token usage. Missing token readings are null. |
| `cc3_workflow_batch` | readonly | `{"ids":["00000000000000000000000000000000"]}` | [查询] Get terse status for up to 50 distinct workflow IDs in one request. |
| `cc3_workflow_control` | production | `{"id":"00000000000000000000000000000000","action":"pause"}` | [计算或调度，需确认] Set queued priority or request pause/cancel/resume at a safe stage boundary. Does not terminate native jobs. |
| `cc3_workflow_detail` | readonly | `{"id":"00000000000000000000000000000000","section":"events"}` | [查询] Read recent events or host performance in time order. |
| `cc3_workflow_list` | readonly | `{}` | [查询] List active and historical workflows. |
| `cc3_workflow_resume` | production | `{"id":"00000000000000000000000000000000"}` | [计算或调度，需确认] Resume at a checkpoint, reconcile SDK identities, never replay ambiguous submissions. |
| `cc3_workflow_status` | readonly | `{"id":"00000000000000000000000000000000"}` | [查询] Read durable state. Set compact=true for a summary. |
| `cc3_workflow_submit` | prepare | `{"request_id":"demo001","image_dir":"C:/CC-mcp/data/demo","output_dir":"C:/CC-mcp/outputs/demo","mode":"prepare","engine_policy":"external"}` | [计算或调度，需确认] Default prepare. Explicit full submits AT, reconstruction and export after local approval. Horizontal XY only. Vertical datum, geoid conversion and absolute accuracy are unverified. |
