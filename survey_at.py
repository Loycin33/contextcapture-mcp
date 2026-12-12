"""Parse real Bentley AT and acquisition exports. Preserve evidence of missing measurements."""
from __future__ import annotations

import json
import math
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from survey_spatial import describe_crs, number, read_xml, write_report


def _value(node, key, integral=False, required=False):
    raw = node.findtext(key)
    if raw is None and not required:
        return None
    v = number(raw, key)
    if v < 0 or (integral and not v.is_integer()):
        raise ValueError(f"Invalid AT report value for {key}")
    return int(v) if integral else v


def _flag(node, key):
    text = node.findtext(key)
    if text is None:
        return None
    if text.strip().lower() not in {"true", "false", "1", "0"}:
        raise ValueError(f"Invalid {key}")
    return text.strip().lower() in {"true", "1"}


def _component_ids(node, key, known):
    items = [e.text.strip() if e.text else "" for e in node.findall(key + "/Id")]
    if len(set(items)) != len(items) or not set(items).issubset(known):
        raise ValueError(f"Unknown or duplicate photo references in {key}")
    return items


def _components(path: Path, ids: set[str]) -> dict | None:
    if not path.is_file():
        return None
    acq = read_xml(path, "AcquisitionReport")
    if _flag(acq, "Intermediate"):
        raise ValueError("Intermediate acquisition report cannot prove final connectivity")
    components = [_component_ids(node, ".", ids) for node in acq.findall("PhotoComponents/Component")]
    all_ids = [i for group in components for i in group]
    if components and (not all(components) or len(all_ids) != len(ids) or set(all_ids) != ids):
        raise ValueError("Acquisition components do not partition all AT photo IDs")
    return dict(components=components, lost=_component_ids(acq, "LostPhotos", ids),
                articulation=_component_ids(acq, "ArticulationPhotos", ids),
                potential_at_issue=_flag(acq, "PotentialATIssue"),
                potential_positioning_issue=_flag(acq, "PotentialPositioningIssue"))


def point_residuals(control_points: list[dict]) -> dict:
    """Per-SRS, per-role residuals from SDK adjusted coordinates and supplied references."""
    if not isinstance(control_points, list):
        raise ValueError("Expected a list of control/check point records")
    names, buckets, rows = set(), defaultdict(list), []
    for p in control_points:
        if not p.get("name") or p["name"] in names or type(p.get("check_point")) is not bool:
            raise ValueError("Missing/duplicate point name or unknown point role")
        names.add(p["name"])
        role = "check" if p["check_point"] else "control"
        category = p.get("category", "full")
        if category not in {"full", "horizontal", "vertical"}:
            raise ValueError("Unknown point category")
        srs = p["srs"]
        row = dict(name=p["name"], role=role, category=category, srs=srs)
        rows.append(row)
        if p.get("estimated") is None:
            row.update(status="not_estimated")
            continue
        if not describe_crs(srs)["metric_grid"]:
            row.update(status="metric_projected_crs_required")
            continue
        a, b = p["estimated"], p["reference"]
        if not isinstance(a, (list, tuple)) or not isinstance(b, (list, tuple)) or len(a) != 3 or len(b) != 3:
            raise ValueError("Expected complete XYZ tuples")
        row.update(status="computed")
        if category != "vertical":
            x, y = [number(a[i], "adjusted") - number(b[i], "reference") for i in (0, 1)]
            row.update(dx_m=x, dy_m=y, horizontal_m=math.hypot(x, y))
        if category != "horizontal":
            row.update(dz_m=number(a[2], "adjusted") - number(b[2], "reference"))
        buckets[role, srs].append(row)

    results = []
    for (role, srs), group in buckets.items():
        summary = dict(role=role, srs=srs, computed=len(group))
        for key, label in (("horizontal_m", "xy"), ("dz_m", "z")):
            values = [p[key] for p in group if key in p]
            summary[label + "_count"] = len(values)
            summary[label + "_rmse_m"] = math.sqrt(statistics.fmean(t*t for t in values)) if values else None
        results.append(summary)
    return dict(groups=results, points=rows, vertical_reference="unverified",
                scope="Estimate minus reference, same projected position CRS. Point independence and vertical datum not established.")


def _sdk_membership(record, ids):
    """Join adjusted Block membership by Photo.id, never by filename or graph order."""
    if record is None:
        return {}, None
    by_id = record.get("by_photo_id") if isinstance(record, dict) else None
    if not isinstance(by_id, dict) or set(by_id) != ids:
        raise ValueError("SDK Photo.id set must exactly match AT XML photo IDs")
    if any(type(value) is not int for value in by_id.values()):
        raise ValueError("Invalid SDK Photo.component")
    counts = Counter(by_id.values())
    for field, component in (("main_component_photos", 1), ("unassigned_photos", 0)):
        if type(record.get(field)) is not int or record[field] != counts[component]:
            raise ValueError(f"SDK count mismatch for {field}")
    posed = record.get("posed_main_component")
    if type(posed) is not int or not 0 <= posed <= counts[1]:
        raise ValueError("Invalid SDK complete pose count for component 1")
    return by_id, dict(source=record.get("source"), scope=record.get("scope"), matched_photos=len(ids),
                       counts={str(key): counts[key] for key in sorted(counts)},
                       main_component_photos=counts[1], unassigned_photos=counts[0],
                       posed_main_component=posed)


def inspect_at(xml: Path, dest: Path, *, control_points: list[dict] | None = None,
               sdk_components: dict | None = None) -> dict:
    xml = Path(xml)
    root = read_xml(xml, "ATReport")
    errors, warnings, rows = [], [], []
    ids = set()
    after = "AutomaticTiePoints/AfterAT/"
    for ph in root.findall("Photos/Photo"):
        key = (ph.findtext("Id") or "").strip()
        file = (ph.findtext("Filename") or "").strip()
        if not key or key in ids or not file:
            raise ValueError("Missing/duplicate photo ID or missing filename")
        ids.add(key)
        rows.append(dict(id=key, file=file, group=ph.findtext("Photogroup"),
                         keypoints=_value(ph, "NumberOfKeyPoints", True),
                         tie_points=_value(ph, after+"NumberOfPoints", True),
                         rms_px=_value(ph, after+"RMSOfReprojectionErrors"),
                         rms_distance_to_rays=_value(ph, after+"RMSOfDistancesToRays"),
                         tested_pairs=_value(ph, "Connections/NumberOfTestedPairs", True),
                         connections=_value(ph, "Connections/NumberOfConnectedPhotos/AfterAT", True)))
    if not rows:
        raise ValueError("AT report has no photos")
    membership, sdk_summary = _sdk_membership(sdk_components, ids)
    if sdk_summary:
        if sdk_summary["unassigned_photos"]:
            warnings.append("SDK_UNASSIGNED_PHOTOS")
        if any(value not in (0, 1) for value in membership.values()):
            warnings.append("SDK_COMPONENT_UNKNOWN")
    acq = _components(xml.parent/"acquisition_report"/"report.xml", ids)
    components = acq["components"] if acq else []
    sizes = [len(c) for c in components]
    lost = set(acq["lost"]) if acq else set()
    by_id = {k: i for i, comp in enumerate(components) for k in comp}
    ties = _value(root, after+"NumberOfPoints", True)
    rms = _value(root, after+"RMSOfReprojectionErrors")
    median_connections = _value(root, "Connections/MedianNumberOfConnectedPhotosPerPhoto/AfterAT")
    connected = sum((p["connections"] or 0) > 0 for p in rows)
    if not components:
        warnings.append("COMPONENTS_UNAVAILABLE")
    elif sum(n > 1 for n in sizes) > 1:
        warnings.append("MULTIPLE_CONNECTED_COMPONENTS")
    if lost:
        warnings.append("LOST_PHOTOS")
    if acq and acq["potential_positioning_issue"]:
        warnings.append("SDK_POSITIONING_WARNING")
    if acq and acq["potential_at_issue"]:
        warnings.append("SDK_AT_WARNING")
    if acq and acq["articulation"]:
        warnings.append("BRIDGE_PHOTOS")
    if not ties or rms is None or not connected:
        errors.append("NO_ADJUSTED_NETWORK")
    if rms is not None and rms > 1.0:
        warnings.append("REVIEW_REPROJECTION")
    if median_connections is not None and median_connections < 4:
        warnings.append("REVIEW_CONNECTIONS")
    for p in rows:
        flags = []
        p["component_index"] = by_id.get(p["id"])
        p["sdk_component"] = membership.get(p["id"])
        if p["sdk_component"] == 0:
            flags.append("SDK_UNASSIGNED")
        elif p["sdk_component"] not in (None, 1):
            flags.append("SDK_COMPONENT_UNKNOWN")
        if p["id"] in lost:
            flags.append("LOST")
        if p["id"] in by_id and sizes[by_id[p["id"]]] == 1:
            flags.append("SINGLETON")
        if p["connections"] is None:
            flags.append("NO_CONNECTION_RECORD")
        elif p["connections"] < 3:
            flags.append("WEAK_LINKS")
        if p["rms_px"] is not None and p["rms_px"] > 1.0:
            flags.append("REVIEW_REPROJECTION")
        p["flags"] = flags
    residuals = point_residuals(control_points or [])
    detail = Path(dest) / "at.json"
    summary = dict(photos=len(rows), connected_photos=connected, main_component=max(sizes, default=None),
                   sdk_components=sdk_summary,
                   component_sizes=sorted(sizes, reverse=True)[:32] if sizes else None,
                   components=len(sizes) if sizes else None, lost_photos=len(lost) if acq else None,
                   singleton_photos=sizes.count(1) if sizes else None, tie_points=ties, rms_px=rms,
                   median_px=_value(root, after+"MedianReprojectionError"), median_connections=median_connections,
                   median_observations_per_tie=_value(root, after+"MedianNumberOfPhotosPerPoint"),
                   median_ties_per_photo=_value(root, after+"MedianNumberOfPointsPerPhoto"),
                   rms_distance_to_rays=_value(root, after+"RMSOfDistancesToRays"),
                   unit=root.findtext("Unit"), georeferenced=_flag(root, "Georeferenced"),
                   residuals=residuals["groups"] or None,
                   warnings=warnings, errors=errors, gate_passed=not errors, detail=str(detail))
    advice = []
    if lost or len(sizes) > 1 or "REVIEW_CONNECTIONS" in warnings:
        advice.append("核对孤立影像、航带衔接、曝光及模糊候选。检查桥接覆盖，必要时补拍。")
    if "SDK_COMPONENT_UNKNOWN" in warnings or "SDK_UNASSIGNED_PHOTOS" in warnings:
        advice.append("对照调整区块逐片核实 SDK 分量归属和完整位姿。未分配照片与连通图中的孤立、丢失照片需分别判断。")
    if "REVIEW_REPROJECTION" in warnings:
        advice.append("按相机组复核焦距、畸变和像点量测，确认原因后再调整标定参数。")
    if summary["georeferenced"] is not True or "SDK_POSITIONING_WARNING" in warnings:
        advice.append("复核定位来源、坐标轴序与控制点约束。无定位不得直接指定投影坐标。")
    if not any(x["role"] == "check" for x in residuals["groups"]):
        advice.append("缺少可计算残差的独立检查点，无法判定绝对测量精度。")
    write_report(detail, dict(summary=summary, photos=rows, acquisition=acq,
                              residuals=residuals, advice=advice, source_version=root.get("version"),
                              scope="Connectivity is distinct from SDK complete-pose counts. Gate checks network presence only."))
    return summary


def _gcp_srs(header):
    match = re.fullmatch(r"WGS84\s+UTM\s+([1-9]|[1-5][0-9]|60)([NS])", header, re.I)
    if match:
        return f"EPSG:{(32600 if match[2].upper() == 'N' else 32700) + int(match[1])}"
    crs = describe_crs(header)
    if not crs["metric_grid"]:
        raise ValueError("Expected projected GCPs in metres")
    return crs["srs"]


def inspect_gcp_list(path: Path, photo_detail: Path, dest: Path) -> dict:
    """Validate XYZ pixelX pixelY filename observations, preserving exact distinct XYZ tuples."""
    path = Path(path)
    if path.stat().st_size > 8 * 1024**2:
        raise ValueError("GCP source exceeds 8 MiB")
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    if not lines:
        raise ValueError("Empty GCP source")
    srs = _gcp_srs(lines[0].strip())
    source = json.loads(Path(photo_detail).read_text(encoding="utf-8"))
    photos = {p["file"]: p for p in source["photos"] if p["decoded"]}
    observations, by_xy = defaultdict(list), defaultdict(set)
    for line_no, raw in enumerate(lines[1:], 2):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        tokens = raw.strip().split(maxsplit=5)
        if len(tokens) != 6:
            raise ValueError(f"Invalid GCP observation on line {line_no}")
        x, y, z, i, j = [number(v, "GCP value") for v in tokens[:5]]
        name = tokens[5].replace("\\", "/")
        photo = photos.get(name)
        if not photo or not (0 <= i < photo["width"] and 0 <= j < photo["height"]):
            raise ValueError(f"Unknown photo or out-of-range measurement on line {line_no}")
        by_xy[x, y].add(z)
        observations[x, y, z].append(dict(photo=name, pixel=[i, j], line=line_no))
    if not observations:
        raise ValueError("No GCP measurements")
    rows = []
    for pos, measurements in observations.items():
        issues = []
        distinct = {p["photo"] for p in measurements}
        if len(distinct) < 2:
            issues.append("INSUFFICIENT_VIEWS")
        if len(distinct) != len(measurements):
            issues.append("REPEATED_VIEW")
        if len(by_xy[pos[:2]]) > 1:
            issues.append("CONFLICTING_ELEVATION")
        rows.append(dict(name=f"P{len(rows)+1}", srs=srs, position=list(pos), measurements=measurements, issues=issues))
    detail = Path(dest) / "gcp.json"
    summary = dict(srs=srs, distinct_xyz=len(rows), measurements=sum(len(v) for v in observations.values()),
                   conflicting_xy=sum(len(values)>1 for values in by_xy.values()),
                   review_required=sum(bool(r["issues"]) for r in rows),
                   eligible_for_review=sum(not r["issues"] for r in rows),
                   status="requires_role_accuracy_and_datum", detail=str(detail))
    write_report(detail, dict(summary=summary, points=rows, scope="No automatic SDK import or assumed point role/accuracy."))
    return summary
