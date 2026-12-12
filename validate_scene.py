"""Independent, read-only verification of a finished Bentley OSGB workflow.

No workflow state, SDK or decoder is imported. Compare every mesh cache entry
with the uncompressed Bentley page itself, then re-walk the native references.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import struct
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

import numpy as np
import shapely as sh
from PIL import Image
from shapely.geometry import shape


def require(ok, message):
    if not ok:
        raise ValueError(message)


def source(path, limit):
    require(
        path.resolve(strict=True) == path and path.is_file(),
        f"Unsafe or missing file {path.name}",
    )
    require(0 < path.stat().st_size <= limit, f"Empty or oversized file {path.name}")
    return path.read_bytes()


def as_json(path):
    def distinct(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), f"Duplicate field in {path.name}")
        return obj

    def number(text):
        n = float(text)
        require(math.isfinite(n), f"Non-finite number in {path.name}")
        return n

    return json.loads(
        source(path, 512 * 1024**2).decode("utf-8-sig"),
        object_pairs_hook=distinct,
        parse_constant=number,
        parse_float=number,
    )


def image_size(data, kind):
    with Image.open(io.BytesIO(data), formats=[kind]) as im:
        require(
            im.width * im.height <= 64 * 1024**2 and getattr(im, "n_frames", 1) == 1,
            "Invalid raster dimensions",
        )
        im.verify()
    with Image.open(io.BytesIO(data), formats=[kind]) as im:
        im.load()
        if kind == "PNG":
            require(
                any(lo != hi for lo, hi in im.convert("RGB").getextrema()),
                "Blank preview",
            )
        return list(im.size)


def bounds(items):
    items = [x["bounds"] for x in items if x["bounds"] is not None]
    if not items:
        return None
    return [
        [reduce_fn(b[i][k] for b in items) for k in range(3)]
        for i, reduce_fn in enumerate((min, max))
    ]


def check_drawable(qa, part, block, seen):
    mesh, texture = part["mesh"], part["texture"]
    require(
        re.fullmatch(r"mesh/[0-9]+-[0-9]+\.bin", mesh)
        and texture == mesh[:-4] + ".jpg"
        and mesh not in seen,
        "Invalid or reused cache path",
    )
    seen.update((mesh, texture))
    n, f = part["vertices"], part["faces"]
    require(
        type(n) is int and type(f) is int and n > 0 and f > 0, "Invalid part counts"
    )
    data = source(qa / mesh, 512 * 1024**2)
    require(len(data) == n * 20 + f * 12, f"Wrong packed mesh length {mesh}")
    attrs = np.frombuffer(data, "<f4", n * 5).reshape(n, 5)
    indices = np.frombuffer(data, "<u4", offset=n * 20)
    require(
        np.isfinite(attrs).all() and indices.max() < n,
        f"Invalid index or coordinate {mesh}",
    )
    xyz, uv = attrs[:, :3], attrs[:, 3:]
    actual = [xyz.min(axis=0).tolist(), xyz.max(axis=0).tolist()]
    require(part["bounds"] == actual, f"Incorrect bounds {mesh}")
    bad = int(np.any((uv < 0) | (uv > 1), axis=1).sum())
    require(part["uv_outside"] == bad, f"UV discrepancy {mesh}")
    # The validated uncompressed writer serializes GL_TRIANGLES (4), Vec3 (16)
    # and Vec2 (15) arrays with a count before the contiguous little-endian data.
    candidates = [indices]
    if indices.max() <= 65535:
        candidates.append(indices.astype("<u2"))
    if indices.max() <= 255:
        candidates.append(indices.astype("u1"))
    require(
        any(struct.pack("<II", 4, 3 * f) + a.tobytes() in block for a in candidates),
        f"Triangles differ from original page {mesh}",
    )
    require(
        struct.pack("<II", 16, n) + xyz.tobytes() in block,
        f"XYZ differs from original page {mesh}",
    )
    require(
        struct.pack("<II", 15, n) + uv.tobytes() in block,
        f"UV differs from original page {mesh}",
    )
    jpg = source(qa / texture, 128 * 1024**2)
    require(
        struct.pack("<III", 2, 1, len(jpg)) + jpg in block,
        f"Texture differs from original {texture}",
    )
    require(
        image_size(jpg, "JPEG") == part["texture_size"],
        f"Wrong JPEG dimensions {texture}",
    )


def check_page(qa, path, record, seen):
    raw = source(path, 128 * 1024**2)
    require(
        len(raw) == record["bytes"]
        and hashlib.sha256(raw).hexdigest() == record["sha256"],
        f"Native OSGB hash mismatch {path.name}",
    )
    require(
        raw.startswith(bytes.fromhex("a10e916c4545fb1a")), f"Invalid OSGB {path.name}"
    )
    positions = [m.start() for m in re.finditer(b"osg::Geometry", raw)]
    parts = record["parts"]
    require(len(positions) == len(parts), f"Drawable count mismatch {path.name}")
    if not positions:
        require(
            b"osg::Node" in raw and b"osg::PagedLOD" not in raw, "Unexpected empty page"
        )
    cursor = 0
    for i, part in enumerate(parts):
        require(part["source"] == path.name, f"Wrong part source {path.name}")
        prefix = raw[cursor : positions[i]]
        ref = part["child"]
        require(
            prefix.count(b"osg::PagedLOD") == int(ref is not None),
            f"Pager count mismatch {path.name}",
        )
        if ref is not None:
            require(
                re.fullmatch(r"[\w.+-]+\.osgb", ref, re.ASCII | re.IGNORECASE)
                and struct.pack("<I", len(ref)) + ref.encode("ascii") in prefix,
                f"Native child reference mismatch {path.name}",
            )
        stop = positions[i + 1] if i + 1 < len(parts) else len(raw)
        check_drawable(qa, part, raw[positions[i] : stop], seen)
        cursor = positions[i]
    require(
        raw.count(b"osg::PagedLOD") == sum(p["child"] is not None for p in parts),
        f"Unaccounted page links {path.name}",
    )
    return len(raw)


def check_tile(name, records, tile):
    visited = set()
    cuts = {"root": [], "medium": [], "leaf": []}

    def walk(file, depth):
        require(
            depth <= 64 and file in records and file not in visited,
            f"Cycle, duplicate, excessive depth or missing reference {file}",
        )
        visited.add(file)
        parts = records[file]["parts"]
        require(depth == 0 or parts, f"Empty refinement {file}")
        for part in parts:
            require(
                type(part["depth"]) is int and part["depth"] == depth,
                f"Wrong page depth {file}",
            )
            ref = part["child"]
            if depth == 0:
                cuts["root"].append(part)
            if depth == 3 or (depth < 3 and ref is None):
                cuts["medium"].append(part)
            if ref is None:
                cuts["leaf"].append(part)
            else:
                walk(ref, depth + 1)

    walk(name + ".osgb", 0)
    require(
        set(records) == visited
        and tile["pages"] == tile["reachable_pages"] == len(visited),
        f"Orphaned pages in {name}",
    )
    require(
        tile["empty"] is (not cuts["leaf"]) and tile["bounds"] == bounds(cuts["leaf"]),
        f"Tile bounds/emptiness disagreement {name}",
    )
    for level, items in cuts.items():
        require(tile[level] == items, f"Wrong {level} scene cut for {name}")
    return cuts


class ReportLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.images = set()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "img":
            self.images.add(attr.get("src"))
        elif tag == "a":
            self.links.add(attr.get("href"))


def same_position(values, expected):
    return (
        isinstance(values, list)
        and all(type(v) in (int, float) and math.isfinite(v) for v in values)
        and values == list(expected)
    )


def check_holes(polygon, geometries, report, scene):
    """Rebuild the bounded complement so jointly omitted or moved voids are caught."""
    x0, y0, x1, y1 = polygon.bounds
    lower, upper = scene["bounds"]
    require(
        lower[0] <= x0 < x1 <= upper[0]
        and lower[1] <= y0 < y1 <= upper[1]
        and same_position(report["covered_bounds"], polygon.bounds),
        "Invalid coverage bounds",
    )
    margin = max(x1 - x0, y1 - y0) * 0.01
    outer = sh.box(x0 - margin, y0 - margin, x1 + margin, y1 + margin)
    regions = sh.get_parts(outer.difference(polygon))
    enclosed = regions[~sh.intersects(regions, outer.boundary)]
    cutoff = (x1 - x0) * (y1 - y0) * 1e-14
    expected = sorted((g for g in enclosed if g.area > cutoff), key=lambda g: -g.area)
    require(
        isinstance(geometries, dict)
        and isinstance(report["holes"], list)
        and len(geometries)
        == len(report["holes"])
        == report["hole_count"]
        == len(expected)
        and report["raw_void_count"] == len(enclosed)
        and report["sliver_area_cutoff"] == cutoff,
        "Hole count or area cutoff mismatch",
    )
    require(
        math.isclose(sum(g.area for g in expected), report["hole_area"], rel_tol=1e-10),
        "Hole total area mismatch",
    )
    for index, (region, hole) in enumerate(zip(expected, report["holes"]), 1):
        key = f"H{index:04d}"
        require(hole["id"] == key and key in geometries, "Hole ID mismatch")
        geom = shape(geometries[key])
        require(
            geom.geom_type == "Polygon"
            and not geom.has_z
            and geom.is_valid
            and geom.equals(region)
            and math.isclose(region.area, hole["area"], rel_tol=1e-10),
            f"Hole {key} differs from uncovered region",
        )
        center = region.representative_point()
        require(
            same_position(hole["bounds"], region.bounds)
            and same_position(hole["xy"], center.coords[0])
            and region.contains(center)
            and not polygon.covers(center),
            f"Hole {key} position or bounds mismatch",
        )
        origin = scene["origin"]
        if origin is not None:
            expected_xy = [center.x + origin[0], center.y + origin[1]]
            require(
                same_position(hole.get("offset_xy"), expected_xy),
                f"Hole {key} origin offset mismatch",
            )
        else:
            require(
                "offset_xy" not in hole, f"Hole {key} has an unsupported origin offset"
            )


def check_report(qa, report, scene):
    links = ReportLinks()
    links.feed(source(qa / "report.html", 128 * 1024**2).decode("utf-8"))
    previews = {"preview.png": 4096, "oblique.png": 3200, "issues.png": 2304}
    require(
        set(previews) <= links.images and "audit.json" in links.links,
        "Incomplete HTML report",
    )
    images = {}
    for name, side in previews.items():
        size = image_size(source(qa / name, 256 * 1024**2), "PNG")
        require(max(size) == side, f"Wrong preview resolution {name}")
        images[name] = size
    require(
        report["preview"]["size"] == images["preview.png"], "Preview metadata mismatch"
    )
    footprint = as_json(qa / "coverage.json")
    require(
        footprint["frame"] == "model-local XY"
        and footprint["origin"] == scene["origin"]
        and footprint["srs"] == scene["srs"],
        "Coverage coordinate frame mismatch",
    )
    polygon = shape(footprint["coverage"])
    require(
        polygon.geom_type in ("Polygon", "MultiPolygon")
        and not polygon.has_z
        and polygon.is_valid
        and not polygon.is_empty
        and math.isclose(
            polygon.area, report["projected_area"], rel_tol=1e-10, abs_tol=1e-8
        ),
        "Invalid coverage geometry",
    )
    check_holes(polygon, footprint["holes"], report, scene)
    return images


def check_coordinates(path, report, scene):
    xml = source(path, 32 * 1024**2)
    require(
        b"<!DOCTYPE" not in xml.upper() and b"\x00" not in xml,
        "Unsupported metadata encoding",
    )
    doc = ET.fromstring(xml.decode("utf-8-sig"))
    require(
        doc.tag == "ModelMetadata"
        and len(doc.findall("SRS")) <= 1
        and len(doc.findall("SRSOrigin")) <= 1,
        "Ambiguous metadata",
    )
    srs = (doc.findtext("SRS") or "").strip() or None
    value = (doc.findtext("SRSOrigin") or "").strip()
    origin = list(map(float, value.split(","))) if value else None
    require(
        origin is None or len(origin) == 3 and all(map(math.isfinite, origin)),
        "Invalid model origin",
    )
    require(
        scene["srs"] == report["output_crs"] == srs
        and scene["origin"] == report["output_origin"] == origin,
        "Model metadata differs from scene and report",
    )
    if srs is None or srs.casefold() == "local":
        require(
            report["coordinate_check"]["status"] == "unverified_local"
            and report["coordinate_check"]["gate_passed"] is False
            and report["horizontal_units"] == "model units"
            and report.get("absolute_accuracy", "unverified") == "unverified"
            and report.get("vertical_reference", "unverified") == "unverified"
            and report.get("absolute_bounds") is None,
            "Local geometry has unsupported accuracy claims",
        )


def _verify(qa, output):
    qa, output = Path(os.path.abspath(qa)), Path(os.path.abspath(output))
    require(
        qa.resolve(strict=True) == qa and output.resolve(strict=True) == output,
        "Redirected scene or model root",
    )
    report, pages, scene = [
        as_json(qa / name) for name in ("audit.json", "pages.json", "scene.json")
    ]
    require(
        report["schema"] == "cc_mcp.osgb/1" and scene["schema"] == "cc_mcp.mesh/1",
        "Unsupported scene or report schema",
    )
    require(
        report["gate_passed"] is True
        and not report["errors"]
        and not report["failed_tiles"],
        "Original structural checks failed",
    )
    require(report["model"] == output.name, "Wrong model in report")
    require(
        report["review_required"] is bool(report["warnings"]), "Review status mismatch"
    )
    check_coordinates(output / "metadata.xml", report, scene)
    roots = {d.name for d in (output / "Data").glob("Tile_*") if d.is_dir()}
    tiles = {t["tile"]: t for t in scene["tiles"]}
    require(
        roots
        and roots == set(tiles) == set(pages)
        and len(tiles) == len(scene["tiles"]) == report["tiles"],
        "Tile directory mismatch",
    )
    require(
        report.get("planned_tiles") in (None, len(tiles)),
        "Submitted tile count mismatch",
    )
    require(
        scene["bounds"] == report["bounds"] == bounds(tiles.values()),
        "Site bounds mismatch",
    )
    expected = {f.relative_to(output).as_posix() for f in output.rglob("*.osgb")}
    indexed = {
        f"Data/{name}/{file}" for name, records in pages.items() for file in records
    }
    require(
        indexed == expected
        and len(indexed)
        == report["files"]
        == report["decoded_pages"]
        == report["reachable_pages"],
        "Model inventory mismatch",
    )
    seen = set()
    cuts = {}
    total = 0
    for name, records in pages.items():
        for file, record in records.items():
            total += check_page(qa, output / "Data" / name / file, record, seen)
        cuts[name] = check_tile(name, records, tiles[name])
    require(total == report["total_bytes"], "OSGB total size mismatch")
    cached = {f.relative_to(qa).as_posix() for f in (qa / "mesh").iterdir()}
    require(
        cached == seen and len(seen) == report["decoded_textures"] * 2,
        "Mesh cache inventory mismatch",
    )
    empty = sorted(n for n in tiles if not cuts[n]["leaf"])
    require(
        empty == sorted(report["empty_tiles"])
        and len(tiles) - len(empty) == report["geometry_tiles"] > 0,
        "Wrong empty tile count",
    )
    pages_at_leaf = sum(len({p["source"] for p in t["leaf"]}) for t in cuts.values())
    require(pages_at_leaf == report["leaf_pages"], "Leaf page count mismatch")
    levels = {}
    for key, record in [("root", report["coarse"]), ("medium", None), ("leaf", report)]:
        parts = [item for cut in cuts.values() for item in cut[key]]
        stats = {
            "faces": sum(p["faces"] for p in parts),
            "vertices": sum(p["vertices"] for p in parts),
            "textures": len(parts),
        }
        levels[key] = stats
        if record is None:
            continue
        require(
            record["level"] == key and all(record[k] == v for k, v in stats.items()),
            f"Incorrect {key} mesh count",
        )
        metrics = {m["tile"]: m for m in record["tile_metrics"]}
        require(
            set(metrics) == roots - set(empty)
            and len(metrics) == len(record["tile_metrics"]),
            "Incomplete tile metrics",
        )
        for name, item in metrics.items():
            require(
                item["faces"] == sum(p["faces"] for p in cuts[name][key])
                and item["vertices"] == sum(p["vertices"] for p in cuts[name][key])
                and item["textures"] == len(cuts[name][key]),
                f"Wrong {key} counts in {name}",
            )
    images = check_report(qa, report, scene)
    return {
        "model": output.name,
        "files": len(indexed),
        "total_bytes": total,
        "tiles": len(tiles),
        "geometry_tiles": len(tiles) - len(empty),
        "empty_tiles": empty,
        "leaf_pages": pages_at_leaf,
        "decoded_textures": len(seen) // 2,
        "root_faces": levels["root"]["faces"],
        "faces": levels["leaf"]["faces"],
        "levels": levels,
        "images": images,
        "output_crs": scene["srs"],
        "output_origin": scene["origin"],
        "coordinate_status": report["coordinate_check"]["status"],
        "hole_count": report["hole_count"],
        "review_required": report["review_required"],
        "native_cache_consistent": True,
    }


def validate(qa: Path, output: Path) -> dict:
    """Raise ValueError on absent, inconsistent, corrupt or unsupported evidence."""
    try:
        return _verify(Path(qa), Path(output))
    except ValueError:
        raise
    except Exception as error:
        raise ValueError(
            f"Invalid scene evidence: {type(error).__name__} {error}"
        ) from error


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("qa", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    print(json.dumps(validate(args.qa, args.output), ensure_ascii=False, indent=2))
