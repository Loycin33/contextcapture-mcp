"""Typed MCP tool declarations and isolated SDK subprocess transport.

The host can import this module without a Bentley installation. The SDK process
uses only the trusted local binding and never imports a module named by a client.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))  # isolated mode (-I) omits the script directory
from sdk_ops import SDKError, check, driver_metadata, obj, settings_schema, validate, validate_driver_options

BINDING = ROOT / "config" / "sdk.local.json"
MODULE = "itwincapturemodelerflex"
MARKER = b"CC_MCP_SDK "
DRIVER = {"type": "string", "minLength": 1, "maxLength": 96}
OPTIONS = {"type": "object", "additionalProperties": True, "maxProperties": 64,
           "description": "Flat driver option IDs from cc3_driver_options. SRS and SRSOrigin belong to the workflow."}
ID = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
REQUEST_ID = {"type": "string", "pattern": "^[a-zA-Z0-9_-]{4,100}$"}
SRS = {"type": "string", "pattern": r"^EPSG:[1-9][0-9]{3,5}(?:\+[1-9][0-9]{3,5})?$"}
NAME = {"type": "string", "minLength": 1, "maxLength": 160}
FILE = {"type": "string", "minLength": 1, "maxLength": 1024,
        "description": "Path relative to the configured data directory."}
REV = {"type": "integer", "minimum": 1, "maximum": 1_000_000}
NUM = {"type": "number", "minimum": -1e10, "maximum": 1e10}
POSITIVE = {"type": "number", "minimum": 1e-8, "maximum": 1e6}
SWITCH = {"type": "boolean"}


def workflow_properties():
    return {
        "at_settings": settings_schema(True),
        "reconstruction_settings": settings_schema(False),
        "driver": {**DRIVER, "default": "OSGB"},
        "driver_options": OPTIONS,
    }


def _array(items, maximum, minimum=0):
    return {"type": "array", "items": items, "minItems": minimum, "maxItems": maximum}


XYZ = _array(NUM, 3, 3)
XY = _array(NUM, 2, 2)
MEASUREMENT = obj({"photo": FILE, "pixel": XY}, ["photo", "pixel"])
CONTROL = obj({
    "name": NAME, "check_point": SWITCH, "srs": SRS, "position": XYZ,
    "horizontal_accuracy": POSITIVE, "vertical_accuracy": POSITIVE,
    "category": {"type": "string", "enum": ["full", "horizontal", "vertical"]},
    "measurements": _array(MEASUREMENT, 10000),
}, ["name", "srs", "position", "check_point", "horizontal_accuracy", "vertical_accuracy", "measurements"])
POSITION = obj({"photo": FILE, "srs": SRS, "position": XYZ, "accurate": SWITCH},
               ["photo", "srs", "position", "accurate"])
CALIBRATION = obj({
    "group": {"type": "integer", "minimum": 0, "maximum": 9999},
    "sensor_mm": POSITIVE, "focal_mm": POSITIVE, "principal_px": XY,
    "brown": obj({**{x: NUM for x in ("k1", "k2", "k3", "p1", "p2")}, "direct": SWITCH},
                 ["k1", "k2", "k3", "p1", "p2", "direct"]),
}, ["group"])
BLOCK = obj({
    "name": NAME, "type": {"type": "string", "enum": ["", "Aerial", "Nadir", "Orbit"]},
    "photos": _array(FILE, 10000), "image_dir": FILE,
    "positions": _array(POSITION, 10000), "control_points": _array(CONTROL, 10000),
    "calibrations": _array(CALIBRATION, 10000),
    "point_clouds": _array(obj({"path": FILE, "srs": SRS}, ["path"]), 100),
    "at_settings": settings_schema(True),
    "downsampling": {"type": "number", "minimum": 0.01, "maximum": 1},
}, ["name"])
PROJECT = {"name": NAME, "description": {"type": "string", "maxLength": 4000},
           "blocks": _array(BLOCK, 100)}


def tools():
    def tool(name, description, fields, required=(), *, read=True):
        return {
            "name": "cc3_" + name,
            "description": description,
            "inputSchema": obj(fields, required),
            "annotations": dict(readOnlyHint=read, destructiveHint=False, idempotentHint=True, openWorldHint=False),
        }

    ref = {"project_id": ID, "revision": REV}
    return [
        tool("sdk_catalog", "Inspect the local SDK runtime, license, registered drivers and optional API inventory. No production.",
             {"detail": SWITCH}),
        tool("driver_options", "Discover typed production options. Optionally validate a candidate without submitting.",
             {"driver": DRIVER, "options": OPTIONS}, ["driver"]),
        tool("project_list", "List managed SDK input projects. Workflow projects remain separate.",
             {"offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
        tool("project_create", "Create and save an isolated CCMX. Photo paths are relative to data. No Engine or AT submission.",
             {"request_id": REQUEST_ID, **PROJECT}, ["request_id", "name"], read=False),
        tool("project_info", "Reopen a managed CCMX by ID, optionally request the source recipe and details.",
             {**ref, "detail": SWITCH}, ["project_id"]),
        tool("project_edit", "Save a new immutable revision. If supplied, blocks replaces the complete input block list.",
             {"request_id": REQUEST_ID, **ref, **PROJECT}, ["request_id", "project_id", "revision"], read=False),
        tool("project_copy", "Create an independent input project from a managed revision in a new private folder.",
             {"request_id": REQUEST_ID, **ref, "name": NAME}, ["request_id", "project_id", "revision"], read=False),
        tool("project_history", "Read revision history without opening the native project.",
             {"project_id": ID}, ["project_id"]),
        tool("project_archive", "Snapshot a revision and its source checksums. External images and point clouds are not embedded.",
             ref, ["project_id", "revision"], read=False),
        tool("project_restore", "Restore a local archive into a new project after verifying external sources. Never overwrite.",
             {"archive_id": ID, "request_id": REQUEST_ID, "name": NAME}, ["archive_id", "request_id"], read=False),
    ]


def _binding():
    try:
        b = json.loads(BINDING.read_text(encoding="utf-8-sig"))
        check(isinstance(b, dict) and b.get("module") == MODULE, "Unsupported SDK module", "SDK_INCOMPATIBLE")
        py, folder = Path(b["python"]), Path(b["bin"])
        check(py.is_absolute() and py.is_file(), "Bound SDK interpreter is unavailable", "SDK_NOT_CONFIGURED")
        check(folder.is_absolute() and folder.is_dir(), "Bound SDK bin folder is unavailable", "SDK_NOT_CONFIGURED")
        return b
    except (OSError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise SDKError("SDK_NOT_CONFIGURED", "Check config/sdk.local.json and the local SDK installation") from exc


def _validate(name, arguments):
    definitions = {t["name"]: t for t in tools()}
    check(name in definitions, "Unknown SDK tool")
    validate(arguments, definitions[name]["inputSchema"])


def invoke(name, arguments):
    """Host-side entry point for tools(). Returns the unwrapped result or SDKError."""
    _validate(name, arguments)
    try:
        request = json.dumps([name, arguments], allow_nan=False).encode("ascii")
    except (ValueError, TypeError) as exc:
        raise SDKError("BAD_PARAMS", "Arguments must be finite JSON") from exc
    check(len(request) <= 16 * 1024**2, "SDK request exceeds 16 MiB")
    if name in ("cc3_project_list", "cc3_project_history", "cc3_project_archive"):
        # Metadata and archive operations do not require an SDK or license check.
        from sdk_ops import project_operation
        return project_operation(None, name, arguments, ROOT / "runtime" / "sdk_projects", ROOT / "data")
    cfg = _binding()
    try:
        proc = subprocess.run([cfg["python"], "-I", "-B", "-X", "utf8", str(Path(__file__).resolve())],
                              input=request, capture_output=True, cwd=ROOT, timeout=600,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SDKError("SDK_PROCESS_FAILED", str(exc)[:300]) from exc
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(MARKER):
            response = json.loads(line[len(MARKER):])
            if "error" in response:
                raise SDKError(response["code"], response["error"])
            if proc.returncode == 0:
                return response["result"]
    raise SDKError("SDK_PROCESS_FAILED", f"SDK process returned {proc.returncode} without a usable result")


REQUIRED = {
    "Project": ("readFromFile", "writeToFile", "setJobQueuePath"),
    "Block": ("getAT", "getPhotogroups", "getControlPoints", "addReconstruction"),
    "ProductionDriverManager": ("getDriverByName", "getDriver", "getNumDrivers"),
    "Production": ("getDriverOptions", "setDriverOptions", "submitProcessing"),
    "PropertyTree": ("dump", "get_string", "put_string"),
    "JobTaskMonitor": ("getPendingJobs", "getRunningJobs", "getEngines"),
}
OPTIONAL = {
    "standalone_jobs": ("LocalJobsAPI", "O2DSpecifications"),
    "native_priority": ("JobTaskMonitor.setJobPriority", "JobPriority.JobPriority_Paused"),
    "native_cancel": ("AT.cancelProcessing", "Production.cancelProcessing"),
    "native_tile_subset": ("Production.setTileExtent", "InternalTileVec"),
    "native_retry": ("Production.canBeResubmitted", "Production.resubmitProcessing"),
    "point_clouds": ("Block.importPointCloud", "Block.getPointClouds"),
    "survey": ("ControlPoint", "Measurement", "Block.getControlPointEstimatedPosition"),
    "block_exchange": ("Project.importBlocks", "Block.exportToBlocksExchangeXML"),
    "geodesy": ("SRSTransformation", "SRS.isValid", "ProjectSRSManager"),
    "tiling": ("Tiling", "TilingType.TilingType_adaptive", "Reconstruction.getEstimatedMemoryUsePerTile"),
    "touchup": ("InternalTile.importTouchup", "InternalTile.getTouchupLevel"),
}


def _has(m, path):
    for part in path.split("."):
        m = getattr(m, part, None)
        if m is None:
            return False
    return True


def catalog(m, detail=False):
    """Reflect the actual Python binding. A registered driver isn't a tested export."""
    missing = [f"{cls}.{method}" for cls, methods in REQUIRED.items() for method in methods
               if not callable(getattr(getattr(m, cls, None), method, None))]
    valid = bool(m.isLicenseValid())
    version = m.version()
    abi = sys.version_info[:2] == (3, 12) and struct.calcsize("P") == 8 and os.name == "nt"
    bin_dir = Path(m.ccBinDir)
    result = {
        "sdk": version, "edition": m.edition(), "module": MODULE,
        "python": platform.python_version(), "bits": 8 * struct.calcsize("P"),
        "compatible": abi and version.split(".")[0] == "26" and not missing,
        "missing_methods": missing, "license": valid,
        "license_error": None if valid else str(m.lastLicenseErrorMsg())[:300],
        "gps_altitude_reference": str(m.getGPSAltitudeReference()),
        "engine_binary_present": (bin_dir.parent.parent / "iTwin Capture Engine/bin/iTwinCaptureEngine.exe").is_file(),
        "api_present": {k: all(_has(m, symbol) for symbol in v) for k, v in OPTIONAL.items()},
        "drivers": [], "scope": "registration_and_metadata_only",
    }
    if hasattr(m, "ProductionDriverManager"):
        manager = m.ProductionDriverManager
        for i in range(manager.getNumDrivers()):
            d = manager.getDriver(i)
            name = d.getShortName()
            row = {"name": name, "type": str(d.getType()).removeprefix("ProductionDriver_"),
                   "label": d.getLongName()}
            try:
                options = driver_metadata(m, name)
                row.update(option_count=len(options), srs="SRS" in options, origin="SRSOrigin" in options)
                if detail:
                    row["options"] = options
            except (ValueError, RuntimeError, KeyError, TypeError) as exc:
                row["metadata_error"] = str(exc)[:200]
            result["drivers"].append(row)
    if detail:
        # No proprietary source or docstrings. These are public symbol names only.
        result["api"] = {
            k: sorted(x for x in dir(v) if not x.startswith("_"))
            for k in dir(m) if not k.startswith("_") and isinstance((v := getattr(m, k)), type)
        }
        result["functions"] = sorted(
            k for k in dir(m) if not k.startswith("_") and callable(getattr(m, k)) and k not in result["api"])
        result["enums"] = {k: sorted(getattr(m, k).names) for k in result["api"]
                           if isinstance(getattr(getattr(m, k), "names", None), dict)}
        result["bin"] = str(bin_dir)
        result["absent"] = {k: [path for path in v if not _has(m, path)] for k, v in OPTIONAL.items()
                            if not result["api_present"][k]}
    return result


def _dispatch(m, name, args):
    _validate(name, args)
    if name == "cc3_sdk_catalog":
        return catalog(m, args.get("detail", False))
    check(m.version().split(".")[0] == "26", "Only the 26.x SDK adapter is validated", "SDK_INCOMPATIBLE")
    if name == "cc3_driver_options":
        driver = args["driver"]
        meta = validate_driver_options(m, driver, args.get("options", {}))
        return {"driver": driver, "options": meta, "validated": args.get("options"), "submitted": False}
    check(m.isLicenseValid(), "Bentley SDK license unavailable", "LICENSE_UNAVAILABLE")
    from sdk_ops import project_operation
    return project_operation(m, name, args, ROOT / "runtime" / "sdk_projects", ROOT / "data")


def _child():
    try:
        name, args = json.load(sys.stdin.buffer)
        cfg = _binding()
        with os.add_dll_directory(cfg["bin"]):
            import itwincapturemodelerflex as m
            check(Path(m.ccBinDir).resolve() == Path(cfg["bin"]).resolve(), "Loaded a different SDK", "SDK_INCOMPATIBLE")
            result = _dispatch(m, name, args)
        encoded = json.dumps({"result": result}, allow_nan=False)
    except Exception as exc:
        encoded = json.dumps({"code": getattr(exc, "code", "SDK_REJECTED"), "error": str(exc)[:500]})
    print("\n" + MARKER.decode("ascii") + encoded, flush=True)


if __name__ == "__main__":
    _child()
