# CC-mcp · 工具索引 / Tool reference

完整参数及约束请查询 MCP `tools/list`。 / Query `tools/list` for schemas and constraints.

| Tool | Required arguments | Purpose |
| --- | --- | --- |
| `cc3_artifact_verify` | id | Recheck the current output inventory and OSGB bytes against the delivery and mesh cache. Read-only. |
| `cc3_block` | id | Manual isolated project operation with no new job submission: create_block |
| `cc3_capabilities` | — | Report implemented tools, recovery granularity and verification scope. |
| `cc3_dashboard` | — | Read local workspace datasets, queue, hardware and notification summaries. |
| `cc3_describe_crs` | srs | Resolve a local EPSG definition and axis units offline. |
| `cc3_driver_options` | driver | Discover typed production options. Optionally validate a candidate without submitting. |
| `cc3_engine_inspect` | id | Inspect the default and private Engine queues. |
| `cc3_engine_restore` | id | Gracefully release an idle Engine lease and check the original heartbeat. |
| `cc3_engine_start` | id | Start a private Engine only for an idle external workflow and only with no existing Engine. |
| `cc3_hardware` | — | Read current CPU, GPU, VRAM, system RAM and disk telemetry. |
| `cc3_health` | — | Check software, license, default queue, hardware, decoder and temporary read/write access. |
| `cc3_import` | id | Manual isolated project operation with no new job submission: import_photos |
| `cc3_layout` | id | Manual isolated project operation with no new job submission: layout |
| `cc3_native_status` | id | Reopen a workflow and read native jobs and queue health. |
| `cc3_project_archive` | project_id, revision | Snapshot a revision and its source checksums. External images and point clouds are not embedded. |
| `cc3_project_copy` | request_id, project_id, revision | Create an independent input project from a managed revision in a new private folder. |
| `cc3_project_create` | request_id, name | Create and save an isolated CCMX. Photo paths are relative to data. No Engine or AT submission. |
| `cc3_project_edit` | request_id, project_id, revision | Save a new immutable revision. If supplied, blocks replaces the complete input block list. |
| `cc3_project_history` | project_id | Read revision history without opening the native project. |
| `cc3_project_info` | project_id | Reopen a managed CCMX by ID, optionally request the source recipe and details. |
| `cc3_project_list` | — | List managed SDK input projects. Workflow projects remain separate. |
| `cc3_project_restore` | archive_id, request_id | Restore a local archive into a new project after verifying external sources. Never overwrite. |
| `cc3_quality_detail` | id, section | Read paginated image, AT or model observations, including local coordinates. No recomputation. |
| `cc3_quality_report` | id | Manual isolated project operation with no new job submission: at_report |
| `cc3_queue_list` | — | Page through unresolved environment, active, queued, waiting and paused workflows. |
| `cc3_reconstruct` | id | Manual isolated project operation with no new job submission: create_reconstruction |
| `cc3_record_usage` | receipt, input_tokens, output_tokens | Record actual client token counts once per client-supplied receipt. |
| `cc3_recover` | id | Manual isolated project operation with no new job submission: recover |
| `cc3_retry` | id, stage | Request the single explicit retry of a failed native job. osgb is the export stage. |
| `cc3_sdk_catalog` | — | Inspect the local SDK runtime, license, registered drivers and optional API inventory. No production. |
| `cc3_submit_at` | id | Continue a waiting workflow from the validated AT stage through the supervisor. |
| `cc3_submit_osgb` | id | Continue a waiting workflow from the validated export stage through the supervisor. |
| `cc3_survey` | image_dir | Inspect local images, EXIF and overlap. Save an independent local survey report. |
| `cc3_transform_xy` | source, target, points | Transform horizontal XY pairs with offline PROJ. No height transformations. |
| `cc3_usage` | — | Read measured tool calls, durations and reported token usage. Missing token readings are null. |
| `cc3_workflow_batch` | ids | Get terse status for up to 50 distinct workflow IDs in one request. |
| `cc3_workflow_control` | id, action | Set queued priority or request pause/cancel/resume at a safe stage boundary. Does not terminate native jobs. |
| `cc3_workflow_detail` | id, section | Read recent events or host performance in time order. |
| `cc3_workflow_list` | — | List active and historical workflows. |
| `cc3_workflow_resume` | id | Resume at a checkpoint, reconcile SDK identities, never replay ambiguous submissions. |
| `cc3_workflow_status` | id | Read durable state. Set compact=true for a summary. |
| `cc3_workflow_submit` | request_id, image_dir, output_dir | Validate and schedule one detached survey → AT → reconstruction → export → audit. Stable request_id deduplicates. Engine handoff requires local approval. |
