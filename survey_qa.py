"""Read-only image inspection, production recommendations, and survey QA API."""
from __future__ import annotations

import hashlib
import math
import os
import statistics
import struct
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np
from PIL import Image
from scipy.spatial import cKDTree

from survey_at import inspect_at, inspect_gcp_list, point_residuals

from survey_spatial import (
    GEOD, describe_crs, lonlat, number, read_pos, suggested_utm, transform_xy,
    verify_coordinates, write_report,
)


class UnsupportedImage(ValueError):
    """The format can be identified but cannot be inspected reliably here."""


def _angle(dms, ref, directions):
    if not isinstance(ref, str) or len(ref) != 1 or ref not in directions:
        raise ValueError("Unsupported EXIF direction")
    d, m, s = [number(value, "DMS component") for value in dms]
    if d < 0 or not (0 <= m < 60 and 0 <= s < 60):
        raise ValueError("Invalid DMS")
    return (d + m / 60 + s / 3600) * (1 if ref == directions[0] else -1)


def _exif(im, row):
    flags = row["flags"]
    exif = im.getexif()
    tags = exif.get_ifd(34665)
    for name, tag in (("make", 271), ("model", 272), ("lens", 42036), ("serial", 42033)):
        row[name] = str(tags.get(tag) or exif.get(tag) or "").strip("\x00 ")[:128]
    for name, tag in (("focal_mm", 37386), ("equiv_35mm", 41989), ("iso", 34855),
                      ("exposure_s", 33434), ("f_number", 33437)):
        if tags.get(tag) is not None:
            try:
                value = number(tags[tag], name)
                if value > 0:
                    row[name] = value
            except ValueError:
                flags.append("INVALID_" + name.upper())
    if tags.get(36867):
        try:
            row["captured"] = datetime.strptime(str(tags[36867]).strip("\x00 "), "%Y:%m:%d %H:%M:%S").isoformat()
        except ValueError:
            flags.append("INVALID_CAPTURE_DATE")
    gps = exif.get_ifd(34853)
    if gps:
        try:
            point = lonlat(_angle(gps[4], gps[3], "EW"), _angle(gps[2], gps[1], "NS"))
            if point == (0, 0):
                flags.append("REVIEW_ZERO_POSITION")
            datum = str(gps.get(18, "")).strip().upper().replace(" ", "").replace("-", "")
            if datum not in ("", "WGS84", "WGS1984"):
                raise ValueError("Unsupported GPS datum")
            row["GPSLongitude"], row["GPSLatitude"] = point
            row["gps_datum"] = "WGS84" if datum else "assumed WGS84"
            if 6 in gps:
                ref = gps.get(5)
                if ref in (0, 1, b"\0", b"\1", None):
                    row["GPSAltitude"] = number(gps[6], "altitude") * (-1 if ref in (1, b"\1") else 1)
                    row["altitude_reference"] = "unknown" if ref is None else "EXIF sign, datum unverified"
                else:
                    flags.append("INVALID_ALTITUDE_REF")
        except (KeyError, ValueError, ZeroDivisionError, TypeError):
            flags.append("INVALID_GPS")


def _read_image(path, name, detector):
    row = {"file": name, "flags": [], "decoded": False, "GPSLongitude": None, "GPSLatitude": None}
    try:
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            row["bytes"] = before.st_size
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024**2), b""):
                digest.update(chunk)
            row["sha256"] = digest.hexdigest()
            stream.seek(0)
            header = stream.read(26)
            stream.seek(0)
            with Image.open(stream, formats=["JPEG", "TIFF", "PNG"]) as im:
                w, h = im.size
                row.update(width=w, height=h, format=im.format, mode=im.mode)
                if w * h > 100_000_000:
                    raise UnsupportedImage("Image exceeds 100 MP analysis limit")
                if getattr(im, "n_frames", 1) != 1:
                    raise UnsupportedImage("Multi-frame image requires explicit frame selection")
                if im.format == "PNG" and header[24] > 8 and header[25] != 0:
                    raise UnsupportedImage("High-bit-depth colour PNG requires explicit radiometric calibration")
                if im.format == "TIFF":
                    bits = im.tag_v2.get(258, (1,))
                    if isinstance(bits, int):
                        bits = (bits,)
                    if len(bits) > 4 or (len(bits) > 1 and max(bits) > 8):
                        raise UnsupportedImage("Multispectral or high-bit-depth colour TIFF requires explicit calibration")
                if im.mode not in {"1", "P", "L", "LA", "RGB", "RGBA", "I;16", "I;16L", "I;16B", "I;16N"}:
                    raise UnsupportedImage(f"Unsupported channel layout or bit depth: {im.mode}")
                try:
                    _exif(im, row)
                except (OSError, ValueError, KeyError, IndexError, TypeError, ZeroDivisionError, OverflowError, struct.error):
                    row["flags"].append("INVALID_EXIF")
                im.load()  # Full decode first. A readable EXIF header/thumbnail is insufficient.
                if im.mode.startswith("I;16"):
                    gray = Image.fromarray((np.asarray(im) >> 8).astype("uint8"))
                    row["flags"].append("REVIEW_16BIT_RANGE")
                else:
                    gray = im.convert("L")
                gray.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
                pixels = np.asarray(gray)
            after = os.fstat(stream.fileno())
            if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                raise ValueError("Source changed while reading")
        if not row.get("focal_mm"):
            row["flags"].append("MISSING_FOCAL")
        if row["GPSLongitude"] is None:
            row["flags"].append("MISSING_EXIF_GPS")
        lap = cv2.Laplacian(pixels, cv2.CV_32F)
        shadow = np.mean(pixels <= 5)
        highlight = np.mean(pixels >= 250)
        mean = pixels.mean()
        row.update(sharpness=round(float(lap.var()), 3), mean_luma=round(float(mean), 2),
                   shadow_pct=round(float(shadow * 100), 3), highlight_pct=round(float(highlight * 100), 3))
        if mean < 28 or shadow > .20:
            row["flags"].append("UNDEREXPOSURE_CANDIDATE")
        if mean > 227 or highlight > .20:
            row["flags"].append("OVEREXPOSURE_CANDIDATE")
        kp, desc = detector.detectAndCompute(pixels, None)
        row.update(decoded=True, keypoints=len(kp))
        return row, (np.float32([k.pt for k in kp]), desc, pixels.shape)
    except (UnsupportedImage, Image.DecompressionBombError) as exc:
        row.update(error=str(exc)[:200])
        row["flags"].append("UNSUPPORTED_RASTER")
        return row, None
    except (OSError, ValueError, SyntaxError, cv2.error, struct.error) as exc:
        row.update(error=str(exc)[:200])
        row["flags"].append("UNREADABLE")
        return row, None


def _overlap(a, b):
    """Symmetric camera-plane footprint screening. Reject weak or localised matches."""
    pa, da, (ha, wa) = a
    pb, db, (hb, wb) = b
    if min(len(pa), len(pb)) < 12:
        return {"status": "too_few_keypoints"}
    candidates = cv2.BFMatcher(cv2.NORM_L2).knnMatch(da, db, k=2)
    unique = {}
    for m, n in candidates:
        if m.distance < .75 * n.distance and (
                m.trainIdx not in unique or m.distance < unique[m.trainIdx].distance):
            unique[m.trainIdx] = m
    if len(unique) < 12:
        return {"status": "too_few_matches", "matches": len(unique)}
    src = pa[[m.queryIdx for m in unique.values()]]
    dst = pb[list(unique)]
    mat, mask = cv2.estimateAffine2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=6)
    if mat is None:
        return {"status": "unstable_transform"}
    keep = mask.ravel() > 0
    matches, inliers = len(unique), int(keep.sum())
    score = {"matches": matches, "inliers": inliers}
    if inliers < 12 or inliers / matches < .30:
        return dict(score, status="insufficient_inliers")
    scales = np.linalg.svd(mat[:, :2], compute_uv=False)
    spread = min(cv2.contourArea(cv2.convexHull(src[keep])) / (wa * ha),
                 cv2.contourArea(cv2.convexHull(dst[keep])) / (wb * hb))
    if (np.linalg.det(mat[:, :2]) <= 0 or scales.min() < .6 or scales.max() > 1.6
            or scales.max() / scales.min() > 1.5 or spread < .02):
        return dict(score, status="weak_support")
    def frame(w, h):
        return np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    warped = cv2.transform(frame(wa, ha)[None, :, :], mat)[0]
    area, _ = cv2.intersectConvexConvex(warped, frame(wb, hb))
    if area <= 0:
        return dict(score, status="invalid_intersection")
    share = min(1., area / max(cv2.contourArea(warped), wb * hb))
    return dict(score, status="estimated", overlap_pct=round(share * 100, 2))


def _position(row):
    if row.get("GPSLongitude") is not None:
        return (row["GPSLongitude"], row["GPSLatitude"])
    return row["pos"][:2] if row.get("pos") else None


def _flight(rows):
    order = [i for i, p in enumerate(rows) if p["decoded"] and not p.get("duplicate_of")]
    timed = bool(order) and all(rows[i].get("captured") for i in order)
    if timed:
        order.sort(key=lambda i: rows[i]["captured"])
    points = [_position(rows[i]) for i in order]
    route = dict(order="capture_time" if timed else "input_order", ordered_indices=order)
    pairs = {(i, j): "sequence" for i, j in zip(order, order[1:])}
    if len(order) < 3 or not all(points):
        route.update(status="incomplete_positions", flight_lines=None)
        return route, pairs
    lon, lat = np.array(points).T
    forward, _, d = GEOD.inv(lon[:-1], lat[:-1], lon[1:], lat[1:])
    step = statistics.median(d)
    if step < .5:
        route.update(status="coincident_positions", flight_lines=None)
        return route, pairs
    jump = max(3 * step, 15)
    directions = []
    for heading, distance in zip(forward, d):
        # Group approximately straight runs and ignore one-edge turn segments.
        if directions and abs((heading - directions[-1][-1] + 180) % 360 - 180) <= 45 and .5 <= distance <= jump:
            directions[-1].append(heading)
        else:
            directions.append([heading])
    lines = []
    cursor = 0
    for run in directions:
        valid = [i for i in range(cursor, cursor + len(run)) if .5 <= d[i] <= jump]
        if len(valid) >= 2:
            ids = order[valid[0]:valid[-1] + 2]
            for i, j in zip(ids, ids[1:]):
                pairs[i, j] = "along_track"
            lines.append(ids)
        cursor += len(run)
    # A subset of pairs close to perpendicular to the current segment provides cross-strip evidence.
    # Prune potential neighbours on a unit sphere, then measure exact WGS84 distance.
    # This avoids a quadratic scan on large blocks and handles the date line.
    phi, lam = np.radians(lat), np.radians(lon)
    sphere = np.column_stack((np.cos(phi)*np.cos(lam), np.cos(phi)*np.sin(lam), np.sin(phi)))
    tree = cKDTree(sphere)
    locations = {index: n for n, index in enumerate(order)}
    on_line = {idx for line in lines for idx in line}
    for line in lines:
        same = set(line)
        for i, j in zip(line, line[1:]):
            near = tree.query_ball_point(sphere[locations[i]], jump / 6_300_000)
            possible = [order[n] for n in sorted(near) if order[n] in on_line and order[n] not in same]
            if not possible:
                continue
            xs, ys = np.array([_position(rows[k]) for k in possible]).T
            point = _position(rows[i])
            angle = GEOD.inv(*point, *_position(rows[j]))[0]
            angles, _, distances = GEOD.inv(np.full_like(xs, point[0]), np.full_like(ys, point[1]), xs, ys)
            eligible = (np.abs(np.cos(np.radians(angles - angle))) < .5) & (distances > .5) & (distances < jump)
            if eligible.any():
                k = possible[int(np.argmin(np.where(eligible, distances, np.inf)))]
                if (k, i) not in pairs:
                    pairs.setdefault((i, k), "cross_track")
    jumps = [[order[i], order[i+1]] for i, v in enumerate(d) if v > jump]
    route.update(status="estimated", flight_lines=len(lines), lines=lines, large_steps=jumps,
                 path_m=round(float(sum(d)), 2), median_step_m=round(float(step), 2),
                 bbox_lonlat=[float(lon.min()), float(lat.min()), float(lon.max()), float(lat.max())])
    return route, pairs


def _median(values):
    return round(float(statistics.median(values)), 2) if values else None


def inspect_photos(paths: list[Path], dest: Path, *, pos_csv: Path | None = None) -> dict:
    """Inspect JPEG/PNG/TIFF without changing originals. POS supplements the QA track only."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest, prefix=".features-") as scratch:
        return _inspect(paths, dest, pos_csv, Path(scratch))


def _inspect(paths, dest, pos_csv, scratch):
    paths = [Path(p).absolute() for p in paths]
    if not paths or len(paths) > 10000:
        raise ValueError("Expected 1–10000 photos")
    root = Path(os.path.commonpath([p.parent for p in paths]))
    names = [p.relative_to(root).as_posix() for p in paths]
    if len(set(n.casefold() for n in names)) < len(names):
        raise ValueError("Repeated input paths")
    pos = read_pos(Path(pos_csv), set(names)) if pos_csv is not None else {}
    detector = cv2.SIFT_create(3500, 3, .02, 10, 1.6, cv2.CV_8U)
    rows, features, groups, hashes = [], [], defaultdict(list), {}
    for path, name in zip(paths, names):
        row, desc = _read_image(path, name, detector)
        if name in pos:
            row["pos"] = pos[name]
            if row["GPSLongitude"] is not None:
                offset = GEOD.inv(*_position(row), *pos[name][:2])[2]
                row["pos_exif_distance_m"] = round(offset, 3)
                if offset > 5:
                    row["flags"].append("POS_EXIF_DISAGREE")
        if row["decoded"]:
            key = tuple(row.get(k) for k in ("make", "model", "serial", "lens", "focal_mm", "width", "height"))
            groups[key].append(len(rows))
            if row["sha256"] in hashes:
                row["duplicate_of"] = hashes[row["sha256"]]
                row["flags"].append("DUPLICATE")
            hashes.setdefault(row["sha256"], name)
        if desc is not None and len(paths) > 300 and desc[1] is not None:
            cache = scratch / f"{len(rows)}.npz"
            np.savez(cache, points=desc[0], descriptors=desc[1], shape=desc[2])
            desc = cache
        rows.append(row)
        features.append(desc)
    cameras = []
    for key, indexes in groups.items():
        med = statistics.median(rows[i]["sharpness"] for i in indexes)
        threshold = max(8, .30 * med if len(indexes) >= 5 else 0)
        for i in indexes:
            rows[i]["group"] = len(cameras)
            if rows[i]["sharpness"] < threshold:
                rows[i]["flags"].append("BLUR_CANDIDATE")
        cameras.append(dict(id=len(cameras), make=key[0], model=key[1], lens=key[3], focal_mm=key[4],
                            width=key[5], height=key[6], count=len(indexes), sharpness_floor=round(threshold, 3)))
    route, candidates = _flight(rows)
    def features_for(i):
        entry = features[i]
        if not isinstance(entry, Path):
            return entry
        with np.load(entry, allow_pickle=False) as cached:
            return cached["points"], cached["descriptors"], cached["shape"].tolist()
    overlaps = [dict(a=i, b=j, kind=kind, **_overlap(features_for(i), features_for(j)))
                for (i, j), kind in candidates.items()]
    good = [x for x in overlaps if x["status"] == "estimated"]
    route["overlap_by_kind"] = {
        kind: dict(pairs=sum(x["kind"] == kind for x in overlaps),
                   estimated=sum(x["kind"] == kind for x in good),
                   median_pct=_median([x["overlap_pct"] for x in good if x["kind"] == kind]))
        for kind in ("along_track", "cross_track", "sequence")
    }
    flags = Counter(f for p in rows for f in p["flags"])
    gps = [_position(p) for p in rows if p["decoded"] and p["GPSLongitude"] is not None]
    decoded = sum(p["decoded"] for p in rows)
    errors, warnings = [], []
    if flags["UNREADABLE"]:
        errors.append("UNREADABLE_IMAGES")
    if flags["UNSUPPORTED_RASTER"]:
        errors.append("UNSUPPORTED_RASTER")
    if len(hashes) < 3:
        errors.append("INSUFFICIENT_UNIQUE_IMAGES")
    if len(gps) < decoded:
        warnings.append("PARTIAL_GPS" if gps else "NO_GPS")
    warnings.extend(k for k in sorted(flags) if k not in {"UNREADABLE", "UNSUPPORTED_RASTER", "MISSING_EXIF_GPS"})
    if len(good) < .5 * len(overlaps):
        warnings.append("LOW_PAIR_SUPPORT")
    if route.get("large_steps"):
        warnings.append("LARGE_FLIGHT_STEPS")
    srs = suggested_utm(gps) if len(gps) == len(rows) else None
    if gps and len(gps) == len(rows) and not srs:
        warnings.append("CHECK_ZONE")
    detail = Path(dest) / "photos.json"
    summary = dict(photos=len(rows), decoded=decoded, unique=len(hashes), gps=len(gps), pos=len(pos),
                   duplicates=flags["DUPLICATE"], corrupt=flags["UNREADABLE"],
                   unsupported=flags["UNSUPPORTED_RASTER"], groups=len(groups),
                   blur_candidates=flags["BLUR_CANDIDATE"], flight_lines=route["flight_lines"],
                   exposure_candidates=flags["UNDEREXPOSURE_CANDIDATE"] + flags["OVEREXPOSURE_CANDIDATE"],
                   median_megapixels=_median([p["width"] * p["height"] / 1e6 for p in rows if p["decoded"]]),
                   input_bytes=sum(p.get("bytes", 0) for p in rows), suggested_srs=srs,
                   overlap_pairs=len(good), pairs_tested=len(overlaps),
                   median_overlap_pct=_median([x["overlap_pct"] for x in good]),
                   errors=errors, warnings=warnings, gate_passed=not errors, detail=str(detail))
    write_report(detail, dict(summary=summary, photos=rows, cameras=cameras, route=route, pairs=overlaps,
                              method="Full raster decode, SHA256, 1280 px luma and Laplacian, SIFT/RANSAC. "
                                     "Overlap is an image-plane estimate, not a flight or survey certificate."))
    return summary


def recommend(photo_summary: dict, available_ram_gib, vram_gib, free_gib) -> dict:
    """Conservative starting point, never an implicit change to the user's chosen layout."""
    notes, errors = [], list(photo_summary["errors"])
    ram = number(available_ram_gib, "available RAM") if available_ram_gib is not None else None
    vram = number(vram_gib, "free VRAM") if vram_gib is not None else None
    disk = number(free_gib, "free disk space") if free_gib is not None else None
    if any(v is not None and v < 0 for v in (ram, vram, disk)):
        raise ValueError("Negative resource values")
    minimum = max(8, math.ceil(photo_summary["input_bytes"] * 6 / 1024**3))
    if disk is None or disk < minimum:
        errors.append("DISK_RESERVE")
    if ram is None or ram < 2:
        errors.append("RAM_RESERVE")
    if vram is None:
        notes.append("GPU_MEMORY_UNKNOWN")
    elif vram < 2:
        notes.append("GPU_MEMORY_LOW")
    scale = min((ram or 0) / 24, (vram if vram is not None else 4) / 8, 1)
    pixels = max(12, photo_summary.get("median_megapixels") or 12)
    tile = max(50, round(150 * math.sqrt(scale * 12 / pixels) / 10) * 10)
    srs = photo_summary["suggested_srs"]
    if not srs:
        notes.append("REVIEW_GEOREFERENCE")
    return dict(suggested_srs=srs or "local", use_gps=bool(srs),
                tile_size=tile if srs else None, tile_unit="m" if srs else None,
                disk_reserve_gib=minimum, errors=errors, warnings=notes, gate_passed=not errors,
                basis="Heuristic from 150 m / 12 MP pilot. Confirm CRS, scale, ROI and SDK tile count before submission.")
