"""Canonical workflow request shared by MCP and the local approval tool."""

from __future__ import annotations

import math
import re

import geo_core as g
import sdk_catalog as sdk
from sdk_ops import obj, validate

NUM = {"type": "number", "minimum": -1e9, "maximum": 1e9}
VEC = {"type": "array", "items": NUM, "minItems": 3, "maxItems": 3}
PROJECTED_AUDITS = frozenset({"OSGB", "LAS", "Orthophoto/DSM"})
AUDITED_DRIVERS = PROJECTED_AUDITS | {"OBJ", "PLY", "3MX", "Cesium 3D Tiles"}
SURVEY = obj({k: sdk.BLOCK["properties"][k] for k in ("positions", "control_points", "calibrations")})
FIELDS = {
    "request_id": sdk.REQUEST_ID,
    "image_dir": {"type": "string", "description": "Absolute directory under an approved input root."},
    "output_dir": {"type": "string", "description": "New exclusive directory under an approved output root."},
    "mode": {"default": "prepare", "type": "string", "enum": ["prepare", "full"]},
    "engine_policy": {"type": "string", "enum": ["external", "approved_idle_handoff"]},
    "output_crs_policy": {"type": "string", "enum": ["report_actual", "require_layout_crs"]},
    "accept_partial_export": {
        "type": "boolean",
        "description": "Explicitly accept an experimental export with no independent audit. Remains PARTIAL.",
    },
    "srs": {"type": "string", "pattern": "^(?:local|EPSG:[1-9][0-9]{3,5})$"},
    "use_gps": {"type": "boolean"},
    "priority": {"type": "integer", "minimum": 0, "maximum": 100},
    "min_tiles": {"type": "integer", "minimum": 1, "maximum": 10000},
    "tile_size": {"type": "number", "minimum": 1, "maximum": 10000},
    "tiling": {"type": "string", "enum": ["grid", "volume", "adaptive", "single"]},
    "target_memory_gb": {"type": "number", "minimum": 1, "maximum": 512},
    "min_oriented_fraction": {"type": "number", "minimum": 0.5, "maximum": 1},
    "max_rms_px": {"type": "number", "minimum": 0.01, "maximum": 20},
    "grid_origin": VEC,
    "roi": {
        **VEC,
        "minItems": 6,
        "maxItems": 6,
        "description": "xmin,xmax,ymin,ymax,zmin,zmax in reconstruction coordinates.",
    },
    "tiles": {
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": 128},
        "minItems": 1,
        "maxItems": 10000,
    },
    "survey": SURVEY,
    **sdk.workflow_properties(),
}
REQUIRED = ["request_id", "image_dir", "output_dir"]
DEFAULTS = {
    "mode": "prepare",
    "engine_policy": "external",
    "srs": "local",
    "use_gps": False,
    "priority": 50,
    "min_tiles": 1,
    "tile_size": 150,
    "tiling": "grid",
    "target_memory_gb": 8,
    "min_oriented_fraction": 0.90,
    "at_settings": {},
    "reconstruction_settings": {},
    "driver": "OSGB",
    "driver_options": {},
    "survey": {},
}
NATIVE_KEYS = (
    "driver",
    "driver_options",
    "at_settings",
    "reconstruction_settings",
    "target_memory_gb",
    "roi",
    "grid_origin",
    "tiles",
    "survey",
)


def schema(raw):
    if type(raw) != dict:
        g.arm("BAD_PARAMS", "Expected a request object")
    a = {**DEFAULTS, **raw}
    a.setdefault("output_crs_policy", "report_actual" if a["srs"] == "local" else "require_layout_crs")
    try:
        # Driver keys and values are checked against native metadata before any Engine operation.
        validate(
            {k: v for k, v in a.items() if k != "driver_options"},
            obj({k: v for k, v in FIELDS.items() if k != "driver_options"}, REQUIRED),
        )
    except sdk.SDKError as e:
        g.arm(e.code, str(e))
    opts = a["driver_options"]
    if (
        type(opts) != dict
        or len(opts) > 64
        or any(
            type(v) not in (str, float, bool, int)
            or isinstance(v, float)
            and not math.isfinite(v)
            or len(str(v)) > 256
            or not re.fullmatch(r"[A-Za-z][\w.]{0,99}", k)
            or k in ("SRS", "SRSOrigin")
            for k, v in opts.items()
        )
    ):
        g.arm("BAD_PARAMS", "Expected typed driver options. Spatial settings come from the workflow.")
    if a["driver"] == "Internal":
        g.arm("UNSUPPORTED_DRIVER", "Internal reference model has no verified external export")
    if a["mode"] == "prepare" and a["engine_policy"] != "external":
        g.arm("MODE_DENIED", "Preparation never takes over an Engine")
    if a["mode"] == "full":
        if a["driver"] not in AUDITED_DRIVERS and not a.get("accept_partial_export"):
            g.arm("AUDIT_UNAVAILABLE", "该驱动缺少独立验收。仅实验导出可显式接受 PARTIAL 结果。")
        if a["output_crs_policy"] == "require_layout_crs" and a["driver"] not in PROJECTED_AUDITS:
            g.arm("CRS_AUDIT_UNAVAILABLE", "该格式无法验证目标投影。请核对交付要求和输出坐标策略。")
        if a["driver"] == "Orthophoto/DSM":
            for kind in ("Orthophoto", "DSM"):
                if opts.get(kind + ".Enabled", True) and opts.get(kind + ".Format", "GeoTIFF") != "GeoTIFF":
                    g.arm("AUDIT_UNAVAILABLE", "栅格独立验收仅支持 GeoTIFF。")
    if a["driver"] == "OSGB" and a["mode"] == "full":
        size = opts.get("MaximumTextureSize", 8192)
        if (
            opts.get("TextureEnabled", True) is not True
            or opts.get("LODScope", "TileWise") != "TileWise"
            or opts.get("LODType") == "BingMaps"
            or type(size) is not int
            or not 1 <= size <= 8192
        ):
            g.arm(
                "OSGB_AUDIT_UNSUPPORTED",
                "Audited OSGB requires tile-wise textured output, no Bing Maps, and textures up to 8192 px.",
            )
    if a["srs"] != "local":
        if (
            not a["use_gps"]
            and not a["survey"].get("positions")
            and a["at_settings"].get("adjustmentConstraints") != "ControlPoints"
        ):
            g.arm("BAD_CRS", "Projected CRS requires real photo positions or controlled adjustment")
        from survey_spatial import describe_crs

        try:
            metric = describe_crs(a["srs"])["metric_grid"]
        except ValueError as exc:
            g.arm("BAD_CRS", str(exc))
        if not metric:
            g.arm("BAD_CRS", "Reconstruction grids require projected axes in metres")
    elif a["output_crs_policy"] == "require_layout_crs":
        g.arm("BAD_CRS", "Local coordinates have no independently verified EPSG code")
    if a["at_settings"].get("adjustmentConstraints") == "ControlPoints":
        controls = [pt for pt in a["survey"].get("control_points", []) if not pt["check_point"]]
        if len(controls) < 3 or any(len(pt["measurements"]) < 2 for pt in controls):
            g.arm("BAD_PARAMS", "Control adjustment needs at least three multi-view control points")
    if a.get("grid_origin") and a["tiling"] not in ("grid", "volume"):
        g.arm("BAD_PARAMS", "Grid origin requires a regular grid")
    if a.get("roi") and any(lo >= hi for lo, hi in zip(a["roi"][::2], a["roi"][1::2])):
        g.arm("BAD_PARAMS", "ROI bounds must be increasing")
    if "tiles" in a and len(set(a["tiles"])) != len(a["tiles"]):
        g.arm("BAD_PARAMS", "Repeated tile")
    if a["tiling"] == "single" and a["min_tiles"] > 1:
        g.arm("BAD_PARAMS", "Single tile conflicts with minimum tile count")
    a["image_dir"] = g.scoped(a["image_dir"], g.DATA, True)
    a["output_dir"] = g.scoped(a["output_dir"], g.OUT, False)
    return a
