"""Independent, offline geodetic checks. No reconstructed coordinates are edited."""
from __future__ import annotations

import csv
import json
import math
import re
import statistics
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

from pyproj import CRS, Geod, Transformer, network
from pyproj.exceptions import ProjError

GEOD = Geod(ellps="WGS84")


def write_report(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
                       encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read_xml(path: Path, expected: str) -> ET.Element:
    # The Bentley export uses UTF-8. Refuse DTD expansion, alternative encodings and oversized reports.
    with path.open("rb") as stream:
        raw = stream.read(32 * 1024**2 + 1)
    if len(raw) > 32 * 1024**2 or b"\x00" in raw or b"<!DOCTYPE" in raw.upper():
        raise ValueError(f"Unsupported or oversized {expected} XML")
    root = ET.fromstring(raw.decode("utf-8-sig"))
    if root.tag != expected:
        raise ValueError(f"Expected {expected}, found {root.tag}")
    return root


def number(value, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"Invalid {label}")
    try:
        x = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid {label}") from exc
    if not math.isfinite(x):
        raise ValueError(f"Non-finite {label}")
    return x


def lonlat(lon, lat):
    x, y = number(lon, "longitude"), number(lat, "latitude")
    if abs(x) > 180 or abs(y) > 90:
        raise ValueError("Invalid geographic coordinates")
    return x, y


def read_pos(path: Path, names: set[str]) -> dict:
    """Validate WGS84 decimal-degree camera positions. Do not silently feed these into the SDK."""
    if path.stat().st_size > 8 * 1024**2:
        raise ValueError("POS exceeds 8 MiB")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if reader.fieldnames != ["file", "longitude", "latitude", "altitude"]:
            raise ValueError("Expected POS columns file,longitude,latitude,altitude")
        rows = {}
        for row in reader:
            key = row["file"]
            if None in row or key not in names or key in rows:
                raise ValueError(f"Unknown or duplicate POS record on line {reader.line_num}")
            x, y = lonlat(row["longitude"], row["latitude"])
            z = number(row["altitude"], "altitude") if row["altitude"] != "" else None
            rows[key] = [x, y, z]
    if not rows:
        raise ValueError("Empty POS")
    return rows


def suggested_utm(coords: list[tuple[float, float]]) -> str | None:
    """Offer a single UTM zone only for unambiguous WGS84 coverage."""
    choices = set()
    for x, y in coords:
        if not -80 <= y <= 84 or (x == 0 and y == 0):
            return None
        zone = min(60, math.floor((x + 180) / 6) + 1)
        if 56 <= y < 64 and 3 <= x < 12:
            zone = 32
        if 72 <= y <= 84 and 0 <= x < 42:
            zone = 31 if x < 9 else 33 if x < 21 else 35 if x < 33 else 37
        choices.add(f"EPSG:{(32600 if y >= 0 else 32700) + zone}")
    return choices.pop() if len(choices) == 1 else None


def _crs(srs: str) -> CRS:
    match = re.fullmatch(r"(?:EPSG:|urn:ogc:def:crs:EPSG:[^:]*:|https?://www\.opengis\.net/def/crs/EPSG/[^/]+/)([1-9][0-9]{3,5})",
                         srs.strip(), re.I)
    if not match:
        raise ValueError("Expected EPSG identifier")
    try:
        crs = CRS.from_epsg(int(match[1]))
    except ProjError as exc:
        raise ValueError("Unknown EPSG identifier in the local PROJ database") from exc
    if not (crs.is_geographic or crs.is_projected) or crs.is_compound:
        raise ValueError("Expected a horizontal geographic or projected CRS")
    return crs


def describe_crs(srs: str) -> dict:
    if srs == "local":
        return dict(srs=srs, name="Local", kind="local", metric_grid=False, axes=[],
                    vertical_reference="unverified")
    crs = _crs(srs)
    area = crs.area_of_use
    return dict(srs=crs.to_string(), name=crs.name, kind="projected" if crs.is_projected else "geographic",
                metric_grid=crs.is_projected and len(crs.axis_info) == 2 and all(
                    math.isclose(axis.unit_conversion_factor, 1.0) for axis in crs.axis_info),
                axes=[{"name": a.name, "direction": a.direction, "unit": a.unit_name}
                      for a in crs.axis_info],
                area_wgs84=list(area.bounds) if area else None, vertical_reference="unverified")


def _transformer(source, target):
    if network.is_network_enabled():
        raise ValueError("PROJ networking is enabled; offline verification required")
    try:
        return Transformer.from_crs(source, target, always_xy=True, allow_ballpark=False)
    except ProjError as exc:
        raise ValueError(f"No verified offline transformation for {source} to {target}") from exc


def _inside(area, x, y):
    west, south, east, north = area
    return ((west <= x <= east) if west <= east else (x >= west or x <= east)) and south <= y <= north


def transform_xy(points, source: str, target: str) -> dict:
    """Horizontal transforms only, always x,y (longitude,latitude for geographic inputs)."""
    if not isinstance(points, (list, tuple)) or not 1 <= len(points) <= 10000:
        raise ValueError("Expected 1–10000 point pairs")
    src, dst = _crs(source), _crs(target)
    tr = _transformer(src, dst)
    geographic = _transformer(src, src.geodetic_crs)
    rows = []
    for pt in points:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError("Exactly two horizontal ordinates required")
        x, y = lonlat(*pt) if src.to_epsg() == 4326 else (number(pt[0], "x"), number(pt[1], "y"))
        if all(axis.unit_name == "degree" for axis in src.geodetic_crs.axis_info[:2]):
            location = geographic.transform(x, y, errcheck=True)
            for crs in (src, dst):
                if crs.area_of_use and not _inside(crs.area_of_use.bounds, *location):
                    raise ValueError(f"Point outside {crs.to_string()} area of use")
        a, b = tr.transform(x, y, errcheck=True)
        rows.append([number(a, "output x"), number(b, "output y")])
    return dict(points=rows, source=source, target=target, operation=tr.description,
                operation_accuracy_m=tr.accuracy if tr.accuracy >= 0 else None,
                axis_order="xy", vertical_reference="unchanged")


def _triple(raw):
    values = raw.split(",") if isinstance(raw, str) else raw
    if not isinstance(values, (tuple, list)) or len(values) != 3:
        raise ValueError("Expected three origin ordinates")
    return [number(c, "origin") for c in values]


def verify_coordinates(metadata_xml: Path, photo_detail: Path, target_crs: str,
                       expected_origin=None, *, local_centers=None) -> dict:
    """Check the actual export against the workflow's projected, rounded EXIF-median origin policy."""
    errors = []
    result = dict(target_crs=target_crs, errors=errors, gate_passed=False,
                  vertical_reference="unverified", absolute_accuracy="unverified",
                  basis="Native metadata and independent offline PROJ, median EXIF origin")
    try:
        md = read_xml(Path(metadata_xml), "ModelMetadata")
        if len(md.findall("SRS")) != 1 or len(md.findall("SRSOrigin")) != 1:
            raise ValueError("Missing or ambiguous SRS/SRSOrigin")
        srs = md.findtext("SRS").strip()
        actual = _triple(md.findtext("SRSOrigin"))
        result.update(output_crs=srs, output_origin=actual)
        if expected_origin is not None:
            wanted = _triple(expected_origin)
            if max(abs(a - b) for a, b in zip(actual, wanted)) > .001:
                errors.append("ORIGIN_MISMATCH")
        if target_crs == "local":
            result["basis"] = "Local origin recorded. No independent georeferencing evidence."
            result["status"] = "unverified_local"
            return result
        info = describe_crs(target_crs)
        if _crs(target_crs) != _crs(srs):
            raise ValueError("OUTPUT_CRS_MISMATCH")
        if not info["metric_grid"]:
            raise ValueError("METRIC_GRID_REQUIRED")
        data = json.loads(Path(photo_detail).read_text(encoding="utf-8-sig"))
        rows = data["photos"] if isinstance(data, dict) else data
        if not rows:
            raise ValueError("EXIF_FOOTPRINT_MISSING")
        ll = [lonlat(p["GPSLongitude"], p["GPSLatitude"]) for p in rows]
        lo, la = zip(*ll)
        if max(lo) - min(lo) > 180:
            raise ValueError("Antimeridian crossing needs an explicit origin policy")
        if info["area_wgs84"]:
            if not all(_inside(info["area_wgs84"], *pt) for pt in ll):
                errors.append("OUTSIDE_CRS_AREA")
        median = [statistics.median(lo), statistics.median(la)]
        tr = _transformer(4326, target_crs)
        predicted = tr.transform(*median, errcheck=True)
        delta = [u - v for u, v in zip(actual, predicted)]
        result.update(exif_median_lonlat=median, projected_median_xy=list(predicted), delta_xy_m=delta,
                      operation=tr.description)
        if max(map(abs, delta)) > .501:
            errors.append("ORIGIN_EXIF_MEDIAN_MISMATCH")
        points = [actual[:2]]
        if local_centers is not None:
            points = []
            for center in local_centers:
                if len(center) < 2:
                    raise ValueError("Missing local center ordinates")
                points.append([number(center[i], "center") + actual[i] for i in (0, 1)])
            if not points:
                raise ValueError("No decoded tile centers supplied")
        inverse = _transformer(target_crs, 4326)
        geographic = [inverse.transform(*p, errcheck=True) for p in points]
        roundtrip = max(math.dist(p, tr.transform(*q, errcheck=True)) for p, q in zip(points, geographic))
        result.update(roundtrip_max_m=roundtrip, decoded_centers=len(points) if local_centers is not None else 0)
        if roundtrip > .01:
            errors.append("ROUNDTRIP_MISMATCH")
        # Coarse footprint check only. Flight height and camera orientation are not assumed.
        if local_centers is not None:
            xs, ys = zip(*(tr.transform(*p, errcheck=True) for p in ll))
            pad = max(100., math.hypot(max(xs) - min(xs), max(ys) - min(ys)) * .5)
            outside = [i for i, (x, y) in enumerate(points)
                       if not (min(xs)-pad <= x <= max(xs)+pad and min(ys)-pad <= y <= max(ys)+pad)]
            result.update(footprint_pad_m=pad, outside_center_indices=outside)
            if outside:
                errors.append("TILE_CENTERS_OUTSIDE_EXIF")
    except (OSError, ET.ParseError, ValueError, KeyError, TypeError, ProjError) as exc:
        errors.append(str(exc)[:300])
    result.update(gate_passed=not errors, status="failed" if errors else "consistent")
    return result
