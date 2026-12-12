"""Checked, offline Bentley operations. No submission, queue, or Engine control.

This module imports no proprietary code at import time. The caller supplies the
module from the SDK interpreter. Settings names follow the installed SDK.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
import uuid
import zipfile


class SDKError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def check(ok, message, code="BAD_PARAMS"):
    if not ok:
        raise SDKError(code, message)


def obj(props, required=()):
    return dict(type="object", properties=props, required=list(required), additionalProperties=False)


def validate(value, schema, where="arguments"):
    """Validate the JSON Schema subset actually used by our tools, including nested values."""
    kind = schema.get("type")
    types = {
        "string": (str,), "object": (dict,), "integer": (int,), "number": (int, float),
        "boolean": (bool,), "array": (list,),
    }
    if kind:
        check(type(value) in types[kind], f"{where} must be a {kind}")
    if "enum" in schema:
        check(value in schema["enum"], f"{where} must be one of {schema['enum']}")
    if kind == "object":
        props = schema.get("properties", {})
        missing = set(schema.get("required", [])) - value.keys()
        check(not missing, f"{where} missing {sorted(missing)}")
        check(len(value) <= schema.get("maxProperties", 100000), f"{where} contains too many properties")
        for k, v in value.items():
            if k not in props and schema.get("additionalProperties") is True:
                check(type(v) in (str, int, float, bool), f"{where}.{k} must be scalar")
                continue
            check(k in props, f"{where}: unknown field {k}")
            validate(v, props[k], f"{where}.{k}")
    elif kind == "array":
        check(schema.get("minItems", 0) <= len(value) <= schema["maxItems"], f"{where} length out of range")
        for i, item in enumerate(value):
            validate(item, schema["items"], f"{where}[{i}]")
    elif kind == "string":
        check("\0" not in value and schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 4096),
              f"Invalid {where} length or NUL")
        if "pattern" in schema:
            check(re.fullmatch(schema["pattern"], value), f"Invalid {where} syntax")
    elif kind in ("number", "integer"):
        check(-1e100 <= value <= 1e100 and math.isfinite(value), f"{where} must be finite")
        check(schema.get("minimum", -1e100) <= value <= schema.get("maximum", 1e100),
              f"{where} out of range")


# Field -> (SDK enum class, constant prefix, supported suffixes).
AT_ENUMS = {
    "keyPointsDensity": ("KeyPointsDensity", "KeyPointsDensity_", "normal high"),
    "pairSelectionMode": ("ATPairSelectionMode", "ATPairMode_", "default similarImagesOnly exhaustive sequence loop"),
    "componentConstructionMode": ("ComponentConstructionMode", "ComponentConstructionMode_", "onePass multiPass"),
    "photogroupEstimationMode": ("PhotogroupEstimationMode", "PhotogroupEstimationMode_", "onePass multiPass"),
    "splatsPreprocessing": ("SplatsPreprocessing", "SplatsPreprocessing_", "none atlas"),
    "colorEqualizationPreprocessing": ("ColorEqualizationPreprocessing", "ColorEqualizationPreprocessing_", "none blockwise ML"),
    "targetsExtraction": ("TargetsExtraction", "TargetsExtraction_", "QR AprilTags ChiliTags Checkerboards Disabled"),
    "rigSynchro": ("RigSync", "RigSync_", "strict loose"),
    "adjustmentConstraints": ("AdjustmentAndPositioning", "Positioning_",
                              "None Automatic ControlPoints PointClouds PositionMetadata RotationMetadata UserConstraints"),
}
REC_ENUMS = {
    "geometryPrecisionMode": ("GeometryPrecisionMode", "GeometryPrecision_", "medium high extra ultra"),
    "geometrySimplificationMode": ("GeometrySimplificationMode", "GeometrySimplification_", "standard planar"),
    "holeFillingMode": ("HoleFillingMode", "HoleFilling_", "smallHoles allHoles"),
    "pairSelectionMode": ("ReconstructionPairSelectionMode", "ReconstructionPairSelection_", "generic forStructuredAerialDataset"),
    "colorEqualizationMode": ("ColorEqualizationMode", "ColorEqualization_",
                              "none standard blockwise standardIncludingThermal blockwiseIncludingThermal"),
    "textureSource": ("TextureSourcePriority", "TextureSourcePriority_", "Smart PhotoFirst PointCloudFirst"),
    "untexturedRegionsRepresentation": ("UntexturedRegionsRepresentation",
                                       "UntexturedRegionsRepresentation_", "uniformColor inpaintingCompletion"),
    "type": ("ReconstructionType", "Type_", "3d 25d"),
}


def settings_schema(at):
    enums = AT_ENUMS if at else REC_ENUMS
    fields = {k: {"type": "string", "enum": suffixes.split()} for k, (_, _, suffixes) in enums.items()}
    if at:
        fields["pairSelectionMaxDistance"] = dict(type="integer", minimum=1, maximum=100000)
    else:
        fields.update({k: dict(type="number", minimum=0, maximum=1e6) for k in (
            "geometryResolutionLimit", "textureResolutionLimit", "geometrySimplificationTolerance", "resolution")})
        fields["geometrySimplificationToleranceIsInPixels"] = {"type": "boolean"}
    return obj(fields)


def _matches(actual, expected):
    if type(expected) in (float, int) and type(actual) in (float, int):
        return math.isclose(actual, expected, rel_tol=1e-7, abs_tol=1e-10)
    return actual == expected


def _apply_settings(m, target, params, at):
    validate(params, settings_schema(at))
    if not params:
        return {}
    enums = AT_ENUMS if at else REC_ENUMS
    cfg = target.getSettings()
    for k, value in params.items():
        if k in enums:
            cls, prefix, _ = enums[k]
            value = getattr(getattr(m, cls), prefix + value, None)
            check(value is not None, f"Missing {cls} member for {k}", "SDK_INCOMPATIBLE")
        setattr(cfg, k, value)
    check(target.setSettings(cfg) is not False, "SDK rejected settings for this project", "SDK_REJECTED")
    return _read_settings(target, params, enums)


def _read_settings(target, params, enums):
    saved = target.getSettings()
    result = {}
    for k, expected in params.items():
        value = getattr(saved, k)
        if k in enums:
            value = str(value).removeprefix(enums[k][1])
        check(_matches(value, expected), f"SDK changed {k} to {value}", "SDK_READBACK_MISMATCH")
        result[k] = value
    return result


def apply_at(m, at, settings):
    """Keep r2's explicit splat opt-out unless deliberately requested."""
    validate(settings, settings_schema(True))
    return _apply_settings(m, at, {"splatsPreprocessing": "none", **settings}, True)


def apply_reconstruction(m, rec, settings):
    return _apply_settings(m, rec, settings, False)


def _pairs(pairs):
    # PropertyTree.dump() repeats "Item" keys for enum choices. Plain json.loads
    # discards all but the last value, e.g. LAZ would become the only choice.
    out = {}
    for key, item in pairs:
        if key == "Item":
            out.setdefault(key, []).append(item)
        else:
            check(key not in out, f"Ambiguous metadata key {key}", "SDK_INCOMPATIBLE")
            out[key] = item
    return out


def _typed(kind, text):
    if kind == "Bool":
        check(str(text).lower() in ("true", "false", "1", "0"), "Invalid SDK boolean", "SDK_INCOMPATIBLE")
        return str(text).lower() in ("true", "1")
    if kind == "Double":
        v = float(text)
        check(math.isfinite(v), "Non-finite SDK value", "SDK_INCOMPATIBLE")
        return v
    return int(text) if kind == "Int" else text


def _flatten(tree, prefix=""):
    out = {}
    for key, data in tree.items():
        if not isinstance(data, dict) or "Type" not in data:
            continue
        kind = data["Type"]
        name = prefix + key
        if kind == "Group":
            out.update(_flatten(data, name + "."))
            continue
        item = {"type": kind, "label": data.get("Name", key)}
        if "Default" in data:
            item["default"] = _typed(kind, data["Default"])
        if "Item" in data:
            item["choices"] = [{"label": e["Name"], "value": _typed(kind, e["Value"])} for e in data["Item"]]
        # File paths, custom presets and spatial metadata are deliberately outside
        # end-user driver_options. They need a separately validated workflow.
        item["configurable"] = (
            kind in ("Bool", "Double", "Int") or "choices" in item or name == "Orthophoto.NoDataValue"
        )
        out[name] = item
    return out


def driver_metadata(m, name):
    driver = m.ProductionDriverManager.getDriverByName(name)
    check(driver is not None and driver.getShortName() == name, f"Driver not registered: {name}", "UNSUPPORTED_DRIVER")
    tree = m.PropertyTree()
    driver.getOptionsMetaDescription(tree)
    return _flatten(json.loads(tree.dump(), object_pairs_hook=_pairs))


def validate_driver_options(m, name, options, *, spatial=False):
    check(type(options) is dict, "Driver options must be an object")
    meta = driver_metadata(m, name)
    for field, value in options.items():
        check(field in meta, f"{name} has no {field} option", "UNSUPPORTED_OPTION")
        item = meta[field]
        if spatial and field == "SRS":
            check(isinstance(value, str) and re.fullmatch(r"EPSG:[1-9]\d{3,5}(?:\+[1-9]\d{3,5})?", value)
                  and m.SRS.isValid(value), "Invalid SDK target SRS", "BAD_CRS")
        elif spatial and field == "SRSOrigin":
            check("SRS" in options and type(value) is str and len(value) < 180 and len(value.split(",")) == 3,
                  "Origin requires SRS and three coordinates", "BAD_CRS")
            try:
                check(all(math.isfinite(float(v)) for v in value.split(",")), "Invalid origin", "BAD_CRS")
            except ValueError as exc:
                raise SDKError("BAD_CRS", "Invalid origin") from exc
        else:
            check(item["configurable"], f"{field} cannot be supplied as a driver option", "UNSUPPORTED_OPTION")
            kind = {"Bool": "boolean", "Double": "number", "Int": "integer", "String": "string"}[item["type"]]
            schema: dict[str, Any] = {"type": kind}
            if "choices" in item:
                schema["enum"] = [entry["value"] for entry in item["choices"]]
            if kind == "integer":
                schema.update(minimum=-2147483648, maximum=2147483647)
            if field in ("SamplingDistance", "PointSamplingDistance", "MaximumScreenSpaceError"):
                schema.update(minimum=1e-9, maximum=1e7)
            if field in ("MaximumTextureSize", "MaxImagePartDimension"):
                schema.update(minimum=1, maximum=65536)
            if field == "GS.ReferenceTileSize":
                schema.update(minimum=0, maximum=1e7)
            if field == "Orthophoto.NoDataValue":
                schema["pattern"] = r"\d{1,3} \d{1,3} \d{1,3}"
            validate(value, schema, field)
            if field == "Orthophoto.NoDataValue":
                check(max(map(int, value.split())) <= 255, "RGB values must be within 0..255")
    if name == "Orthophoto/DSM":
        keys = ("Orthophoto.Enabled", "TemperatureMap.Enabled", "DSM.Enabled")
        check(any(options.get(k, meta.get(k, {}).get("default")) for k in keys), "All raster outputs disabled")
    return meta


def apply_driver(m, production, driver, options):
    """Configure a new Production, check typed readback. Never set destination or submit."""
    meta = validate_driver_options(m, driver, options, spatial=True)
    production.setDriverName(driver)
    check(production.getDriverName() == driver, f"SDK rejected {driver}", "SDK_REJECTED")
    if not options:
        return {}
    tree = production.getDriverOptions()
    for key, value in options.items():
        getattr(tree, "put_" + meta[key]["type"].lower())(key, value)
    production.setDriverOptions(tree)
    saved = production.getDriverOptions()
    result = {}
    for key, expected in options.items():
        raw = saved.get_string(key, "__MISSING__")
        check(raw != "__MISSING__", f"SDK did not retain {key}", "SDK_READBACK_MISMATCH")
        actual = _typed(meta[key]["type"], raw)
        if key == "SRSOrigin":
            parts = raw.split(",")
            ok = len(parts) == 3 and all(math.isclose(float(a), float(b), abs_tol=1e-6, rel_tol=0)
                                         for a, b in zip(parts, expected.split(",")))
        else:
            ok = _matches(actual, expected)
        check(ok, f"SDK changed {key} to {actual}", "SDK_READBACK_MISMATCH")
        result[key] = actual
    return result


def _local(path, root):
    """Check each segment before resolving. Refuse reparse points, ADS and device names."""
    path, root = Path(path), Path(root)
    check(path.is_absolute() and path.is_relative_to(root), "Outside local workspace", "PATH_INVALID")
    for segment in path.parts[1:]:
        check(segment not in (".", "..") and not segment.endswith((" ", ".")) and
              not re.search(r'[<>:"|?*\x00-\x1f]', segment) and not Path(segment).is_reserved(),
              "Invalid local path component", "PATH_INVALID")
    for component in [*reversed(path.parents), path]:
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        check(not component.is_symlink() and not getattr(info, "st_file_attributes", 0) & 1024,
              "Reparse points not allowed", "PATH_INVALID")
    check(path.resolve() == path, "Path alias not allowed", "PATH_INVALID")
    return path


def _source(root, ref):
    relative = Path(ref)
    check(not relative.anchor and ".." not in relative.parts and relative.parts,
          "Use a path relative to data", "PATH_INVALID")
    return _local(root / relative, root)


def _xyz(pt):
    check(pt is not None, "Coordinate unavailable", "BAD_CRS")
    xyz = [pt.x, pt.y, pt.z]
    check(all(math.isfinite(v) for v in xyz), "Non-finite coordinates", "BAD_CRS")
    return xyz


def _ecef(m, srs, pos):
    check(m.SRS.isValid(srs), f"Unsupported SRS {srs}", "BAD_CRS")
    pt = m.SRSTransformation(srs, "EPSG:4978").transform(m.Point3d(*pos))
    check(6e6 < math.hypot(*_xyz(pt)) < 7e6, "Implausible terrestrial ECEF position", "BAD_CRS")
    return pt


def _photos(block, root):
    photos = {}
    groups = block.getPhotogroups()
    for i in range(groups.getNumPhotogroups()):
        group = groups.getPhotogroup(i)
        for photo in group.getPhotoArray():
            key = _local(Path(photo.imageFilePath), root)
            check(key not in photos, "Ambiguous duplicate photo")
            photos[key] = photo
    return photos


def _inside(pixel, size):
    check(size is not None and 0 <= pixel[0] < size.width and 0 <= pixel[1] < size.height,
          "Pixel coordinates outside the image")


def apply_input(m, p, b, params, *, data_root=None):
    """Apply structured survey data before saving an editable input Block.

    Positions override pose data AND metadata. Partial POS sets would mix sensor
    EXIF with external coordinates, so all imported photos must be covered.
    """
    from sdk_catalog import BLOCK
    fields = ("positions", "control_points", "calibrations")
    validate(params, obj({k: BLOCK["properties"][k] for k in fields}))
    check(b.isEditable(), "Input block is locked", "SDK_REJECTED")
    root = data_root or Path(__file__).resolve().parent / "data"
    photos = _photos(b, root) if params.get("control_points") or params.get("positions") else {}
    groups = b.getPhotogroups()
    manager = p.getProjectSRSManager()
    stats = {key: len(params.get(key, [])) for key in fields}

    def photo_for(ref):
        path = _source(root, ref)
        check(path in photos, f"Unknown block photo {ref}")
        return photos[path]

    if stats["positions"]:
        check(stats["positions"] == len(photos), "POS requires exactly one position for every photo")
        seen = set()
        for row in params["positions"]:
            photo = photo_for(row["photo"])
            check(photo.id not in seen, "Duplicate POS observation")
            seen.add(photo.id)
            srs, xyz = row["srs"], row["position"]
            point = _ecef(m, srs, xyz)
            photo.pose.center = point
            photo.poseMetadata.center = m.Point3d(*xyz)
            photo.poseMetadata.srsId = manager.getOrCreateProjectSRSId(srs, srs)
            photo.poseMetadata.accurateCenter = row["accurate"]
            check(_xyz(photo.pose.center) == _xyz(point) and _xyz(photo.poseMetadata.center) == xyz,
                  "POS readback failed", "SDK_READBACK_MISMATCH")
        b.setPositioningLevel(m.PositioningLevel.PositioningLevel_georeferenced)
        check(b.isGeoreferenced(), "SDK did not retain georeferencing", "SDK_READBACK_MISMATCH")

    seen_groups = set()
    for row in params.get("calibrations", []):
        i = row["group"]
        check(i < groups.getNumPhotogroups() and i not in seen_groups and len(row) > 1,
              "Unknown, repeated or empty calibration group")
        seen_groups.add(i)
        group = groups.getPhotogroup(i)
        if "sensor_mm" in row:
            group.sensorSize_mm = row["sensor_mm"]
        if "focal_mm" in row:
            group.focalLength_mm = row["focal_mm"]
        if "principal_px" in row:
            _inside(row["principal_px"], group.imageDimensions)
            group.principalPoint = m.Point2d(*row["principal_px"])
        if "brown" in row:
            check(group.cameraModelType == m.CameraModelType.CameraModelType_perspective,
                  "Brown distortion needs a perspective camera")
            distortion = m.Distortion()
            for field, value in row["brown"].items():
                setattr(distortion, field, value)
            group.distortion = distortion
        check(group.hasValidFocalLengthData(), "Calibration does not produce a valid focal length")

    control = b.getControlPoints()
    names = {control.getControlPoint(i).name.casefold() for i in range(control.getNumControlPoints())}
    n0 = control.getNumControlPoints()
    stats["check_points"] = 0
    stats["underobserved"] = []
    for row in params.get("control_points", []):
        name = row["name"]
        check(name.strip() and name.casefold() not in names, "Duplicate or empty survey point name")
        names.add(name.casefold())
        srs = row["srs"]
        _ecef(m, srs, row["position"])
        point = m.ControlPoint()
        point.name = name
        point.checkPoint = row["check_point"]
        stats["check_points"] += int(point.checkPoint)
        point.category = getattr(m.ControlPointCategory, "ControlPoint_" + row.get("category", "full"))
        point.horizontalAccuracy = row["horizontal_accuracy"]
        point.verticalAccuracy = row["vertical_accuracy"]
        point.srsId = manager.getOrCreateProjectSRSId(srs, srs)
        point.position = m.Point3d(*row["position"])
        measured = set()
        for item in row["measurements"]:
            ph = photo_for(item["photo"])
            check(ph.id not in measured, "Repeated photo for a survey point")
            measured.add(ph.id)
            _inside(item["pixel"], ph.imageDimensions)
            measure = m.Measurement()
            measure.photoId = ph.id
            measure.imagePosition = m.Point2d(*item["pixel"])
            point.addMeasurement(measure)
        if len(measured) < 2:
            stats["underobserved"].append(name)
        control.addControlPoint(point)
    check(control.getNumControlPoints() == n0 + stats["control_points"],
          "Control point count mismatch", "SDK_READBACK_MISMATCH")
    b.setChanged()
    return stats


def control_point_report(m, p, block):
    """Report native intersections in each survey point's *own* SRS, never a fabricated zero."""
    manager = p.getProjectSRSManager()
    srs_map = {s.id: s.definition for s in
               (manager.getProjectSRS(i) for i in range(manager.getNumProjectSRS()))}
    points = block.getControlPoints()
    at = block.getAT()
    adjusted = at is not None and at.getJobStatus() == m.JobStatus.Job_completed
    rows = []
    for i in range(points.getNumControlPoints()):
        point = points.getControlPoint(i)
        srs = srs_map.get(point.srsId)
        estimate = None
        if adjusted and srs and block.isGeoreferenced() and point.getNumMeasurements() >= 2:
            ecef = block.getControlPointEstimatedPosition(point)
            if ecef is not None:
                estimate = _xyz(m.SRSTransformation("EPSG:4978", srs).transform(ecef))
        rows.append({"name": point.name, "srs": srs, "check_point": point.checkPoint,
                     "category": str(m.ControlPointCategory.values[point.category]).removeprefix("ControlPoint_"),
                     "measurements": point.getNumMeasurements(), "reference": _xyz(point.position),
                     "estimated": estimate})
    return rows


# Managed projects are input snapshots. A revision always gets a new CCMX and
# a new private queue. Neither user-supplied project paths nor customer CCMX
# files can be opened here. Workflow jobs live in their own, disjoint store.
PHOTO_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}
CLOUD_EXT = {".ptx", ".e57", ".las"}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(path):
    h = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _walk(root):
    def failed(exc):
        raise SDKError("INPUT_UNREADABLE", str(exc)) from exc

    for base, folders, files in os.walk(root, onerror=failed):
        for name in folders:
            _local(Path(base) / name, root)
        for name in files:
            yield _local(Path(base) / name, root)


def _recipe(spec, data):
    """Freeze image directory membership and fingerprint external data."""
    from sdk_catalog import PROJECT
    validate(spec, obj(PROJECT, ["name"]), "project")
    spec = deepcopy(spec)
    check(spec["name"].strip(), "Empty project name")
    spec.setdefault("description", "")
    spec.setdefault("blocks", [])
    names, inputs = set(), {}
    for block in spec["blocks"]:
        name = block["name"].strip().casefold()
        check(name and name not in names and not re.search(r'[\\/:\x00-\x1f]', name),
              "Invalid or duplicate Block name")
        names.add(name)
        if "image_dir" in block:
            check("photos" not in block, "Use either image_dir or photos")
            folder = _source(data, block.pop("image_dir"))
            check(folder.is_dir(), "Missing image folder", "INPUT_MISSING")
            paths = []
            for item in _walk(folder):
                if item.suffix.lower() in PHOTO_EXT:
                    paths.append(item.relative_to(data).as_posix())
                    check(len(paths) <= 10000, "Too many photos in block")
            check(paths, "No supported photos found", "INPUT_MISSING")
            block["photos"] = sorted(paths)
        seen = set()
        for ref, suffixes in ([(v, PHOTO_EXT) for v in block.get("photos", [])] +
                              [(cloud["path"], CLOUD_EXT) for cloud in block.get("point_clouds", [])]):
            path = _source(data, ref)
            check(path not in seen, f"Duplicate source {ref}")
            seen.add(path)
            check(path.suffix.lower() in suffixes, f"Unsupported input {ref}")
            check(path.is_file() and path.stat().st_size, f"Missing or empty source {ref}", "INPUT_MISSING")
            if ref not in inputs:
                inputs[ref] = _digest(path)
    check(len(_json([spec, inputs]).encode()) < 32 * 1024**2, "Project manifest too large")
    return spec, inputs


def _err(status):
    check(status.isNone(), str(status.message), "SDK_REJECTED")


def _create_native(m, dest, data, recipe):
    """Construct a fresh project. Only SDK-created private queue metadata is permitted."""
    folder = dest.parent
    folder.mkdir()
    queue = folder / "private"
    queue.mkdir()
    project = m.Project()
    # The SDK derives the CCMX filename from setName, so a user label is
    # metadata only. Keep a fixed, internal file path and set description.
    project.setProjectFilePath(str(dest))
    project.setDescription(recipe["description"])
    check(project.setJobQueuePath(str(queue)), "Private queue rejected", "SDK_REJECTED")
    _err(project.writeToFile())
    counts = []
    configured = []
    for row in recipe["blocks"]:
        block = m.Block(project)
        project.addBlock(block)
        block.setName(row["name"])
        block.setBlockType(row.get("type", ""))
        if "downsampling" in row:
            block.setPhotoDownsamplingRate(float(row["downsampling"]))
        photos = block.getPhotogroups()
        for ref in row.get("photos", []):
            ph = photos.addPhotoInAutoMode(str(_source(data, ref)))
            check(ph is not None, f"SDK could not import {ref}", "SDK_REJECTED")
        if photos.getNumPhotos() and all(ph.pose.center is not None for ph in _photos(block, data).values()):
            block.setPositioningLevel(m.PositioningLevel.PositioningLevel_georeferenced)
        for cloud in row.get("point_clouds", []):
            srs = cloud.get("srs", "")
            check(not srs or m.SRS.isValid(srs), "Invalid point cloud SRS", "BAD_CRS")
            _err(block.importPointCloud(str(_source(data, cloud["path"])), srs))
        survey = {k: row[k] for k in ("positions", "calibrations", "control_points") if k in row}
        counts.append(apply_input(m, project, block, survey, data_root=data))
        _err(project.writeToFile())
        if row.get("at_settings"):
            check(block.isReadyForAT(), "Input block is not ready for AT settings", "SDK_REJECTED")
            adjusted = m.Block(project)
            project.addBlock(adjusted)
            check(adjusted.setBlockTemplate(m.BlockTemplate.Template_adjusted, block),
                  "AT template rejected", "SDK_REJECTED")
            adjusted.setName("AT " + row["name"])
            configured.append(apply_at(m, adjusted.getAT(), row["at_settings"]))
            adjusted.setChanged()
            _err(project.writeToFile())
    check(dest.is_file(), "SDK did not write the expected CCMX", "SDK_READBACK_MISMATCH")
    return {"survey": counts, "at_settings": configured}


def _inspect_native(m, dest, recipe, detail):
    """Reopen after writer destruction to catch lazy-save or identity mismatches."""
    project = m.Project()
    _err(project.readFromFile(str(dest)))
    check(Path(project.getJobQueuePath()) == dest.parent / "private",
          "Unexpected project queue", "SDK_READBACK_MISMATCH")
    expected = [(row, adjusted) for row in recipe["blocks"]
                for adjusted in ([False, True] if row.get("at_settings") else [False])]
    check(project.getNumBlocks() == len(expected), "Block count changed", "SDK_READBACK_MISMATCH")
    blocks = []
    for i, (row, adjusted) in enumerate(expected):
        block = project.getBlock(i)
        if not block.isLoaded():
            _err(block.load())
        groups = block.getPhotogroups()
        control = block.getControlPoints()
        at = block.getAT()
        check(not at or not at.getJobName(), "Managed project contains an unexpected job", "SDK_READBACK_MISMATCH")
        check(block.getName() == ("AT " if adjusted else "") + row["name"] and
              groups.getNumPhotos() == len(row.get("photos", [])) and
              control.getNumControlPoints() == len(row.get("control_points", [])),
              "Block name, photo or control count changed", "SDK_READBACK_MISMATCH")
        record = {
            "id": str(block.getId()), "name": block.getName(), "type": block.getBlockType(),
            "role": "adjusted_template" if adjusted else "input",
            "photos": groups.getNumPhotos(), "groups": groups.getNumPhotogroups(),
            "point_clouds": block.getPointClouds().getSize(), "points": control.getNumControlPoints(),
            "georeferenced": block.isGeoreferenced(), "positioning": str(block.getPositioningLevel()),
            "ready_for_at": block.isReadyForAT(), "license_limit": block.reachedLicenseLimit(),
            "downsampling": block.getPhotoDownsamplingRate(),
        }
        if detail:
            record["control_points"] = control_point_report(m, project, block)
            record["cameras"] = []
            for idx in range(groups.getNumPhotogroups()):
                g = groups.getPhotogroup(idx)
                record["cameras"].append(dict(group=idx, name=g.name, focal_mm=g.focalLength_mm,
                                              sensor_mm=g.sensorSize_mm, focal_px=g.getFocalLength_px(),
                                              photos=len(g.getPhotoArray())))
        if adjusted:
            check(at is not None, "Lost AT template", "SDK_READBACK_MISMATCH")
            requested = {"splatsPreprocessing": "none", **row["at_settings"]}
            record["at_settings"] = _read_settings(at, requested, AT_ENUMS)
        if not adjusted:
            check(not row.get("positions") or block.isGeoreferenced(), "Lost POS", "SDK_READBACK_MISMATCH")
            check(block.getBlockType() == row.get("type", ""), "Lost Block type", "SDK_READBACK_MISMATCH")
            check(len(row.get("point_clouds", [])) <= record["point_clouds"],
                  "Point clouds missing after reopening", "SDK_READBACK_MISMATCH")
            if "downsampling" in row:
                check(_matches(record["downsampling"], row["downsampling"]),
                      "Lost image downsampling", "SDK_READBACK_MISMATCH")
        blocks.append(record)
    return {"ccmx": str(dest), "native_name": project.getName(), "description": project.getDescription(),
            "file_version": m.Project.getProjectVersion(str(dest)), "blocks": blocks}


def _native_files(dest):
    files = {"project.ccmx": _digest(dest)}
    internal = _local(dest.parent / "Project files", dest.parent)
    if internal.is_dir():
        files.update({p.relative_to(dest.parent).as_posix(): _digest(p)
                      for p in _walk(internal) if p.suffix.lower() not in (".lock", ".db", ".db-wal", ".db-shm")})
    return files


def _archive(archives, dest, entry):
    """No database files or images are packaged. Native files are retained for inspection."""
    receipt = archives / f"{entry['project_id']}-{entry['revision']}.json"
    _local(receipt, archives)
    if receipt.is_file():
        result = json.loads(receipt.read_text(encoding="utf-8"))
        path = _local(archives / (result["archive_id"] + ".zip"), archives)
        check(path.is_file() and _digest(path) == result["sha256"], "Archive changed", "ARCHIVE_INVALID")
        return result
    temporary = archives / (uuid.uuid4().hex + ".tmp")
    with zipfile.ZipFile(temporary, "x", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        archive.writestr("manifest.json", _json({"schema": 1, **entry}))
        for part in entry["native_files"]:
            archive.write(_local(dest.parent / part, dest.parent), "native/" + part)
    digest = _digest(temporary)
    key = digest[:32]
    target = _local(archives / (key + ".zip"), archives)
    if target.exists():
        check(_digest(target) == digest, "Archive ID collision", "ARCHIVE_INVALID")
        temporary.unlink()
    else:
        temporary.rename(target)
    result = {"archive_id": key, "sha256": digest, "path": str(target), "sources_embedded": False,
              "source_count": len(entry["inputs"])}
    staging = archives / (uuid.uuid4().hex + ".tmp")
    staging.write_text(_json(result), encoding="utf-8")
    staging.rename(receipt)
    return result


def _restore_manifest(archives, key):
    path = _local(archives / (key + ".zip"), archives)
    check(path.is_file() and _digest(path)[:32] == key, "Missing or changed archive", "ARCHIVE_INVALID")
    try:
        with zipfile.ZipFile(path) as archive:
            # Never extract arbitrary names or execute a project supplied by an archive.
            info = archive.getinfo("manifest.json")
            check(info.file_size <= 64 * 1024**2, "Oversize archive manifest", "ARCHIVE_INVALID")
            entry = json.loads(archive.read(info))
        check(entry["schema"] == 1 and isinstance(entry["inputs"], dict), "Wrong archive schema", "ARCHIVE_INVALID")
        return entry
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError, TypeError) as exc:
        raise SDKError("ARCHIVE_INVALID", "Cannot parse archive manifest") from exc


def _get(db, pid, revision=None):
    row = db.execute("""SELECT body FROM snapshots WHERE project_id=? AND (? IS NULL OR revision=?)
                        ORDER BY revision DESC LIMIT 1""", (pid, revision, revision)).fetchone()
    check(row, "Unknown project or revision", "NOT_FOUND")
    return json.loads(row[0])


def _summary(entry):
    return {k: entry[k] for k in ("project_id", "revision", "name", "created", "operation", "sdk", "block_count")}


def _managed(db, m, command, a, root, data):
    archives = _local(root / "archives", root)
    if command == "list":
        rows = db.execute("""SELECT body FROM snapshots s WHERE revision = (
            SELECT MAX(revision) FROM snapshots WHERE project_id=s.project_id)
            ORDER BY rowid DESC LIMIT ? OFFSET ?""", (a.get("limit", 30), a.get("offset", 0)))
        return {"projects": [_summary(json.loads(row[0])) for row in rows],
                "total": db.execute("SELECT COUNT(DISTINCT project_id) FROM snapshots").fetchone()[0]}
    if command == "history":
        rows = db.execute("SELECT body FROM snapshots WHERE project_id=? ORDER BY revision DESC", (a["project_id"],))
        history = [_summary(json.loads(row[0])) for row in rows]
        check(history, "Unknown project", "NOT_FOUND")
        return {"history": history}
    if command in ("info", "archive"):
        entry = _get(db, a["project_id"], a.get("revision"))
        dest = _local(root / entry["folder"] / "project.ccmx", root)
        check(dest.is_file() and _native_files(dest) == entry["native_files"],
              "Saved native files are missing or changed", "PROJECT_CHANGED")
        if command == "archive":
            archives.mkdir(exist_ok=True)
            return _archive(archives, dest, entry)
        detail = a.get("detail", False)
        result = {**_summary(entry), **_inspect_native(m, dest, entry["recipe"], detail)}
        if detail:
            result.update(recipe=entry["recipe"], survey=entry["applied"]["survey"],
                          at_settings=entry["applied"]["at_settings"])
        return result

    request = a["request_id"]
    fingerprint = hashlib.sha256(_json([command, a]).encode()).hexdigest()
    prior = db.execute("SELECT fingerprint,body FROM snapshots WHERE request_id=?", (request,)).fetchone()
    if prior:
        check(prior[0] == fingerprint, "Request ID already used", "IDEMPOTENCY_CONFLICT")
        return {**_summary(json.loads(prior[1])), "duplicate": True}
    pid, rev = uuid.uuid4().hex, 1
    spec = {k: a[k] for k in ("name", "description", "blocks") if k in a}
    source = None
    if command in ("copy", "edit"):
        source = _get(db, a["project_id"], a["revision"])
        if command == "edit":
            check(spec, "No project changes requested")
            pid, rev = a["project_id"], a["revision"] + 1
            check(_get(db, pid)["revision"] == a["revision"], "Newer revision exists", "REVISION_CONFLICT")
        spec = {**source["recipe"], **spec}
    elif command == "restore":
        source = _restore_manifest(archives, a["archive_id"])
        spec = {**source["recipe"], **spec}
    else:
        check(command == "create", "Unknown project operation")
    recipe, inputs = _recipe(spec, data)
    if source and "blocks" not in a:
        check(inputs == source["inputs"], "Source content changed since snapshot", "INPUT_CHANGED")
    # Publish an immutable revision only after a successful native save/reopen.
    # An interrupted writer can leave an unreferenced folder, never a half revision.
    dest = _local(root / uuid.uuid4().hex / "project.ccmx", root)
    applied = _create_native(m, dest, data, recipe)
    native = _inspect_native(m, dest, recipe, False)
    check(all(_digest(_source(data, k)) == h for k, h in inputs.items()),
          "Source changed while building project", "INPUT_CHANGED")
    entry = {"project_id": pid, "revision": rev, "name": recipe["name"], "sdk": m.version(),
             "operation": command, "created": datetime.now(timezone.utc).isoformat(),
             "block_count": len(native["blocks"]), "recipe": recipe, "applied": applied,
             "inputs": inputs, "folder": dest.parent.name, "native_files": _native_files(dest)}
    db.execute("INSERT INTO snapshots VALUES (?,?,?,?,?)", (pid, rev, request, fingerprint, _json(entry)))
    return {**_summary(entry), **native, "duplicate": False, "survey": applied["survey"]}


def project_operation(m, name, args, root, data):
    """Caller supplies trusted roots. Only sdk_catalog exposes the MCP argument surface."""
    from sdk_catalog import _validate
    _validate(name, args)
    check(name.startswith("cc3_project_"), "Expected a managed project operation")
    _local(root, root)
    root.mkdir(exist_ok=True, parents=True)
    index = _local(root / "projects.sqlite", root)
    try:
        with closing(sqlite3.connect(index, timeout=4)) as db, db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            check(version in (0, 1), "Unsupported project index version", "INDEX_INCOMPATIBLE")
            if version == 0:
                db.execute("""CREATE TABLE IF NOT EXISTS snapshots (
                    project_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    request_id TEXT UNIQUE NOT NULL, fingerprint TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY (project_id, revision))""")
                db.execute("PRAGMA user_version=1")
            command = name.removeprefix("cc3_project_")
            if command not in ("list", "history", "info"):
                db.execute("BEGIN IMMEDIATE")
            return _managed(db, m, command, args, root, data)
    except sqlite3.OperationalError as exc:
        raise SDKError("PROJECT_INDEX_ERROR", str(exc)) from exc
