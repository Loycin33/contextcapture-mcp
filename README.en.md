# CC-mcp

[简体中文](README.md) · **English** · [Download for Windows](https://github.com/Loycin33/contextcapture-mcp/releases/latest) · [Tool reference](TOOLS.md) · [MIT](LICENSE)

A local stdio MCP server for Bentley iTwin Capture Modeler Flex 26.x on Windows x64. Its 42 tools cover project management, image inspection, aerial triangulation, reconstruction, export, coordinate conversion, queue management and delivery checks.

## 0.2.0 permissions

Copy [policy.example.json](config/policy.example.json) to `config/policy.local.json` and edit locally. Restart after work has stopped. Choose `{"profile":"readonly"}` (20 queries), `{"profile":"prepare"}` (24, default) or `{"profile":"production"}` (42). Read-only queries still record usage. Confirm local writes, project mutations, scheduling and Engine changes individually. Keep approval commands out of model control.

Preparation can import photos and create a project. It stops at PREPARED without AT, reconstruction or export. For actual processing use production, a fresh ID and output, explicit `"mode":"full"`, local review and exact approval. Submit unchanged arguments.

Optional local settings include `"input_roots":["D:/Flights"]`, `"output_roots":["E:/Models"]` and `"stall_seconds":1800`. Use existing non-overlapping local folders without links. Choose a child directory per workflow. Standalone SDK recipes still use paths relative to data.

Offline EPSG transformations use longitude/latitude or easting/northing. Select an appropriate projected metric zone for reconstruction. Use local for an independent site grid. No geoid or height datum conversion. Control and check residuals are grouped separately.

Tested on Windows 11 Pro x64 build 26300, Python 3.10.6 and Modeler Flex 26.0.3.3640 with SDK Python 3.12.8 x64. Run **Diagnose.cmd** for local checks. [Operations](docs/OPERATIONS.md) · [Benchmark](docs/BENCHMARK.md) · [Changelog](CHANGELOG.md) · [CI](https://github.com/Loycin33/contextcapture-mcp/actions)

## Install and verify

1. Install 64-bit **Python 3.10** with pip and the Windows Python launcher. Check with `py -3.10 -V`. The installer downloads pinned dependencies.
2. Download `CC-mcp-0.2.0-windows-x64.zip` from [Releases](https://github.com/Loycin33/contextcapture-mcp/releases/latest). Compare the output of `Get-FileHash .\CC-mcp-0.2.0-windows-x64.zip -Algorithm SHA256` with the published digest. Extract to a permanent writable local directory.
3. Double-click **Install.cmd**. Look for `CC-mcp 0.2.0 - 24 tools` and `Installed`. Merge the generated entry from `config/mcp.local.json` into your client's `mcpServers` object. Preserve other entries. See [example](config/mcp.example.json).
4. For native operations, install and license Bentley software separately. Run **Configure.cmd** and provide the full path to a trusted **Python 3.12 x64** executable with the `itwincapturemodelerflex` binding, the Modeler bin directory and optionally osgconv.exe for OSGB auditing. Press Enter to skip a field. Edit existing [SDK](config/sdk.example.json) and [viewer](config/viewer.example.json) settings in their respective local JSON files and run the wizard again to check the SDK.
5. Restart your client. Ask it to call only `cc3_capabilities` and report the version and tool count. This check works without the SDK. For a native check, run `.\.venv\Scripts\python.exe -I -B cc_mcp.py cc3_sdk_catalog`. Driver registration alone does not verify exports.

## Operating safely

Use a trusted local client. Tools can write projects, launch compute jobs and control the Engine. A client may forward tool results to a model provider. Keep sensitive paths and survey data private. Never expose the server directly to the internet. Only production startup may resume pending work in the installation directory.

Keep photos under `data/` and reserve a new directory under `outputs/` per job. Save the following as `request.local.json`, replacing the paths with your own.

```json
{
  "request_id": "demo-flight-001",
  "image_dir": "C:/CC-mcp/data/flight/images",
  "output_dir": "C:/CC-mcp/outputs/flight-001",
  "mode": "prepare",
  "engine_policy": "external"
}
```

Validate without submission using `.\.venv\Scripts\python.exe support.py review request.local.json`. Only send the request to `cc3_workflow_submit` after review. Reuse the request ID for retries. Use a fresh ID for each new job.

Omitting mode defaults to **prepare**. All full requests require local approval. The default external policy leaves Engine management to the operator. Verify ownership and idle status before handoff. For any full request run `.\.venv\Scripts\python.exe support.py approve request.local.json --request-id <ID>`. Approval alone does not submit work. Never let multiple installations take over the same Engine. Pause and cancel take effect at stage boundaries. Verify absolute accuracy and vertical datum independently.

## Maintenance

- For dependency errors, check Python version, network and write access. Rerun Install.cmd. For missing SDK errors, check the separate SDK interpreter, bin path and license.
- Before upgrading, finish jobs and confirm Engine restoration. Disconnect the client. Install into a new folder and update the client entry. Keep the previous folder for rollback. Never copy live queues. Before uninstalling, remove the client entry and back up data, projects, runtime state and outputs.
- Run tests in a clean development copy after installation with `.\.venv\Scripts\python.exe -m pip install pytest` and `.\.venv\Scripts\python.exe -B -m pytest -q`.
- Report sanitized reproduction steps and error codes in [Issues](https://github.com/Loycin33/contextcapture-mcp/issues).

Independent community project distributed under the [MIT license](LICENSE). Bentley software and third-party components retain their own licenses.
