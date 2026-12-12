"""Independent export inspection, inventory, a portable report and archived logs."""

from __future__ import annotations

import html
import io
import json
import math
import os
import re
import struct
import uuid
import zipfile
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit

import geo_core as g


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _regular(path):
    st = path.lstat()
    _require(
        not path.is_symlink() and not getattr(st, "st_file_attributes", 0) & 1024,
        "Linked or redirected output",
    )
    if path.is_file():
        _require(st.st_size and st.st_nlink == 1, "Empty or multiply linked output")
    else:
        _require(path.is_dir(), "Unexpected output entry")


def local_ref(root, base, ref):
    """Resolve a relative URI one segment at a time, before opening a descriptor."""
    _require(
        isinstance(ref, str) and ref and ref == ref.strip() and base.is_relative_to(root),
        "Invalid model reference",
    )
    raw = unquote(ref, errors="strict").replace("\\", "/")
    parts = urlsplit(raw)
    _require(
        not (parts.scheme or parts.netloc or raw.startswith("/") or re.search(r'[:*?"<>|#\x00-\x1f]', raw)),
        "External or ambiguous reference",
    )
    _regular(root)
    path = root
    for part in (*base.relative_to(root).parts, *raw.split("/")):
        if part == ".":
            continue
        if part == "..":
            _require(path != root, "Reference escapes output")
            path = path.parent
            continue
        _require(
            part and not part.endswith((" ", ".")) and not PureWindowsPath(part).is_reserved(),
            "Invalid path segment",
        )
        path /= part
        _regular(path)
    _require(path.is_file() and path.resolve().is_relative_to(root.resolve()), "Broken model reference")
    return path


def _texture(source):
    from PIL import Image

    with Image.open(source) as image:
        _require(image.width * image.height <= 128 * 1024**2, "Oversized texture")
        image.load()


def obj_check(path, root):
    counts = {"v": 0, "vt": 0, "vn": 0}
    faces = textures = 0
    materials, used = set(), set()
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            line = line.partition("#")[0].strip()
            if not line:
                continue
            key, *items = line.split()
            if key in counts:
                size = 2 if key == "vt" else 3
                _require(
                    len(items) >= size and all(math.isfinite(float(v)) for v in items),
                    "Invalid OBJ coordinate",
                )
                counts[key] += 1
            elif key == "f":
                indices = set()
                for item in items:
                    fields = item.split("/")
                    _require(len(fields) <= 3 and fields[0] and fields[-1], "Invalid OBJ face")
                    for slot, raw in enumerate(fields):
                        if not raw and slot == 1:
                            continue
                        idx = int(raw)
                        n = counts[("v", "vt", "vn")[slot]]
                        _require(idx != 0 and abs(idx) <= n, "Invalid OBJ face index")
                        if slot == 0:
                            indices.add(idx if idx > 0 else n + 1 + idx)
                _require(len(indices) == len(items) and len(indices) >= 3, "Repeated or missing OBJ vertex")
                faces += len(items) - 2
            elif key == "usemtl":
                used.add(" ".join(items))
            elif key == "mtllib":
                material = local_ref(root, path.parent, line.split(None, 1)[1])
                with material.open(encoding="utf-8-sig") as mtl:
                    for row in mtl:
                        tokens = row.partition("#")[0].split()
                        if not tokens:
                            continue
                        tag = tokens[0].lower()
                        if tag == "newmtl":
                            materials.add(" ".join(tokens[1:]))
                        if tag.startswith("map_") or tag in ("bump", "norm", "disp", "decal", "refl"):
                            _texture(local_ref(root, material.parent, " ".join(tokens[1:])))
                            textures += 1
    _require(faces and used <= materials, "Empty OBJ or undefined material")
    return {"vertices": counts["v"], "faces": faces, "textures": textures}


def _ply(path):
    """The installed PLY driver produces flat, scalar point clouds."""
    import numpy as np

    kinds = dict(
        zip(
            ("char", "uchar", "short", "ushort", "int", "uint", "float", "double"),
            ("i1", "u1", "i2", "u2", "i4", "u4", "f4", "f8"),
        )
    )
    kinds.update(
        {
            "int8": "i1",
            "uint8": "u1",
            "int16": "i2",
            "uint16": "u2",
            "int32": "i4",
            "uint32": "u4",
            "float32": "f4",
            "float64": "f8",
        }
    )
    with path.open("rb") as stream:
        _require(stream.readline(32).strip() == b"ply", "Missing PLY signature")
        declaration = stream.readline(128).decode("ascii").split()
        _require(
            len(declaration) == 3 and declaration[0] == "format" and declaration[2] == "1.0",
            "Unknown PLY format",
        )
        mode = declaration[1]
        _require(mode in ("ascii", "binary_big_endian", "binary_little_endian"), "Unsupported PLY encoding")
        endian = ">" if mode == "binary_big_endian" else "<"
        fields = {}
        count = None
        while True:
            tokens = stream.readline(8192).decode("ascii").split()
            _require(tokens and stream.tell() <= 65536, "Missing or oversized PLY header")
            if tokens == ["end_header"]:
                break
            if tokens[0] in ("comment", "obj_info"):
                continue
            if tokens[:2] == ["element", "vertex"] and len(tokens) == 3 and count is None:
                count = int(tokens[2])
            elif tokens[0] == "property" and len(tokens) == 3 and tokens[1] in kinds and count:
                _require(tokens[2] not in fields, "Duplicate PLY attribute")
                fields[tokens[2]] = endian + kinds[tokens[1]]
            else:
                raise ValueError("Only scalar vertex PLY point clouds are supported")
        _require(count and count > 0 and {"x", "y", "z"} <= fields.keys(), "Invalid PLY vertex declaration")
        dtype = np.dtype(list(fields.items()))
        if mode == "ascii":
            ranges = [np.iinfo(kind) if kind[1] != "f" else np.finfo(kind) for kind in fields.values()]
            for _ in range(count):
                values = stream.readline(65536).split()
                _require(len(values) == len(fields), "Truncated PLY vertex")
                for val, kind, limits in zip(values, fields.values(), ranges):
                    number = float(val) if kind[1] == "f" else int(val)
                    _require(limits.min <= number <= limits.max, "Out-of-range PLY value")
            _require(not stream.read(1024).strip() and not stream.read(1), "Unexpected PLY trailing data")
        else:
            _require(
                path.stat().st_size == stream.tell() + count * dtype.itemsize, "PLY payload length mismatch"
            )
            remaining = count
            while remaining:
                batch = np.fromfile(
                    stream, dtype=dtype, count=min(remaining, max(1, 8 * 1024**2 // dtype.itemsize))
                )
                _require(len(batch) and all(np.isfinite(batch[k]).all() for k in fields), "Invalid PLY data")
                remaining -= len(batch)
    return {"points": count, "attributes": list(fields), "encoding": mode, "header_valid": True}


def _las(path, options):
    import laspy
    import numpy as np

    with laspy.open(path) as reader:
        header = reader.header
        compressed = bool(header.are_points_compressed)
        _require(compressed == (path.suffix.lower() == ".laz"), "LAS/LAZ extension and compression disagree")
        if "CompressionMethod" in options:
            _require(
                compressed == (options["CompressionMethod"] == "LAZ"), "Requested LAS compression mismatch"
            )
        _require(np.isfinite(header.scales).all() and (header.scales > 0).all(), "Invalid LAS scale")
        count = 0
        low, high = np.full(3, np.inf), np.full(3, -np.inf)
        for chunk in reader.chunk_iterator(200000):
            xyz = np.column_stack((chunk.x, chunk.y, chunk.z))
            _require(len(xyz) and np.isfinite(xyz).all(), "Invalid LAS coordinates")
            low, high = np.minimum(low, xyz.min(axis=0)), np.maximum(high, xyz.max(axis=0))
            count += len(chunk)
        _require(count and count == header.point_count, "LAS point count mismatch")
        _require(
            np.allclose(low, header.mins, rtol=0, atol=header.scales)
            and np.allclose(high, header.maxs, rtol=0, atol=header.scales),
            "LAS bounds mismatch",
        )
        crs = header.parse_crs()
        return {
            "points": count,
            "compressed": compressed,
            "min": low.tolist(),
            "max": high.tolist(),
            "crs": crs.to_string() if crs else None,
        }


def _tiff(path):
    import numpy as np
    import tifffile

    with tifffile.TiffFile(path, _multifile=False) as tif:
        segments = 0
        for page in tif.pages:
            for offset, size in zip(page.dataoffsets, page.databytecounts):
                _require(0 < offset < offset + size <= tif.filehandle.size, "Empty or truncated TIFF segment")
            decoded = 0
            for data, _, _ in page.segments(maxworkers=1):
                _require(data is not None and data.size and not np.isinf(data).any(), "Invalid TIFF segment")
                if np.isnan(data).any():
                    _require(page.nodata is not None and np.isnan(page.nodata), "Unexpected TIFF NaN")
                decoded += 1
            _require(decoded and decoded == len(page.dataoffsets), "TIFF decoded segment count mismatch")
            segments += decoded
        _require(segments, "Empty raster")
        meta = tif.geotiff_metadata or {}
        code = meta.get("ProjectedCSTypeGeoKey") or meta.get("GeographicTypeGeoKey")
        page = tif.pages[0]
        transform = 34264 in page.tags or (33550 in page.tags and 33922 in page.tags)
        for tag in (34264, 33550, 33922):
            if tag in page.tags:
                vals = page.tags[tag].value
                _require(
                    np.isfinite(vals).all() and len(vals) >= {34264: 16, 33550: 3, 33922: 6}[tag],
                    "Invalid GeoTIFF transform",
                )
                if tag == 33550:
                    _require(vals[0] > 0 and vals[1] > 0, "Invalid GeoTIFF pixel scale")
        return {
            "shape": list(page.shape),
            "segments": segments,
            "pages": len(tif.pages),
            "geotiff": tif.is_geotiff,
            "transform_present": transform,
            "crs": "EPSG:" + str(int(code)) if code and int(code) != 32767 else None,
        }


def _read_json(stream, size):
    _require(0 < size <= 32 * 1024**2, "Invalid metadata length")
    data = stream.read(size)
    _require(len(data) == size, "Truncated JSON")

    def object_hook(pairs):
        obj = dict(pairs)
        _require(len(obj) == len(pairs), "Duplicate JSON key")
        return obj

    def invalid_constant(name):
        raise ValueError("Non-finite JSON number " + name)

    value = json.loads(data, object_pairs_hook=object_hook, parse_constant=invalid_constant)
    _require(isinstance(value, dict), "Expected JSON object")
    return value


def _descriptor(path):
    with path.open("rb") as stream:
        return _read_json(stream, path.stat().st_size)


def _3mxb(path, root, seen, done=None):
    done = {} if done is None else done
    if path in done:
        return done[path]
    _require(path not in seen and len(seen) < 128, "3MXB cycle or excessive nesting")
    seen.add(path)
    with path.open("rb") as stream:
        _require(stream.read(5) == b"3MXBO", "Invalid 3MXB signature")
        header = _read_json(stream, int.from_bytes(stream.read(4), "little"))
        _require(header["version"] == 1 and header["nodes"], "Invalid 3MXB header")
        geometry, textures = {}, set()
        for resource in header["resources"]:
            key, kind = resource["id"], resource["type"]
            _require(key and key not in geometry and key not in textures, "Duplicate 3MXB resource")
            if kind == "geometryFile" and resource["format"].lower() == "obj":
                obj_check(local_ref(root, path.parent, resource["file"]), root)
                geometry[key] = resource.get("texture")
            elif kind in ("textureFile", "textureBuffer"):
                if kind == "textureFile":
                    _texture(local_ref(root, path.parent, resource["file"]))
                else:
                    size = resource["size"]
                    _require(0 < size <= 64 * 1024**2, "Invalid 3MX texture size")
                    data = stream.read(size)
                    _require(len(data) == size, "Truncated 3MX texture")
                    _texture(io.BytesIO(data))
                textures.add(key)
            else:
                raise ValueError(
                    "Unsupported 3MXB resource or OpenCTM payload. No independent geometry decoder."
                )
        _require(not stream.read(1), "Trailing 3MXB data")
    _require(all(not v or v in textures for v in geometry.values()), "Unknown 3MX texture")
    count = 0
    for node in header["nodes"]:
        refs = node["resources"]
        _require(isinstance(refs, list) and set(refs) <= geometry.keys(), "Unknown 3MX geometry reference")
        count += len(refs)
        for child in node["children"]:
            count += _3mxb(local_ref(root, path.parent, child), root, seen, done)
    seen.remove(path)
    _require(count, "Empty 3MXB subtree")
    done[path] = count
    return count


def _3mx(path, root):
    tree = _descriptor(path)
    layers = tree["layers"]
    _require(tree.get("3mxVersion") == 1 and layers, "Invalid 3MX descriptor")
    total = 0
    for layer in layers:
        _require(layer["type"] == "meshPyramid", "Unsupported 3MX layer")
        total += _3mxb(local_ref(root, path.parent, layer["root"]), root, set())
    return {"layers": len(layers), "geometry_refs": total}


def _glb(stream, size):
    import numpy as np

    magic, version, length, count, tag = struct.unpack("<4sIII4s", stream.read(20))
    _require(
        (magic, version, length, tag) == (b"glTF", 2, size, b"JSON") and count % 4 == 0, "Invalid GLB header"
    )
    model = _read_json(stream, count)
    _require(
        model["asset"]["version"] == "2.0" and not model.get("extensionsRequired"),
        "Unsupported glTF or compressed data",
    )
    n, tag = struct.unpack("<I4s", stream.read(8))
    _require(tag == b"BIN\0" and n % 4 == 0 and n + 28 + count == size, "Invalid GLB binary block")
    buffers = model["buffers"]
    _require(
        len(buffers) == 1 and "uri" not in buffers[0] and 0 <= n - buffers[0]["byteLength"] <= 3,
        "Invalid or external GLB buffer",
    )
    base = stream.tell()
    views = model["bufferViews"]
    for view in views:
        off, length = view.get("byteOffset", 0), view["byteLength"]
        _require(
            view["buffer"] == 0 and off >= 0 and length > 0 and off + length <= buffers[0]["byteLength"],
            "Out-of-range GLB view",
        )
    for image in model.get("images", []):
        _require(
            "uri" not in image and 0 <= image["bufferView"] < len(views), "External or missing GLB image"
        )
        view = views[image["bufferView"]]
        _require(view["byteLength"] <= 64 * 1024**2, "Oversized texture")
        stream.seek(base + view.get("byteOffset", 0))
        _texture(io.BytesIO(stream.read(view["byteLength"])))

    def values(index, vertex, limit=None):
        _require(0 <= index < len(model["accessors"]), "Missing GLB accessor")
        item = model["accessors"][index]
        _require(
            "sparse" not in item
            and item["type"] == ("VEC3" if vertex else "SCALAR")
            and 0 <= item["bufferView"] < len(views),
            "Unsupported GLB accessor",
        )
        view = views[item["bufferView"]]
        kind = ({5126: "<f4"} if vertex else {5121: "u1", 5123: "<u2", 5125: "<u4"}).get(
            item["componentType"]
        )
        _require(kind, "Unsupported GLB position or index storage")
        components = 3 if vertex else 1
        width = np.dtype(kind).itemsize
        offset, num = item.get("byteOffset", 0), item["count"]
        stride = view.get("byteStride", width * components)
        _require(
            num > 0
            and offset >= 0
            and width * components <= stride <= 252
            and offset + (num - 1) * stride + width * components <= view["byteLength"],
            "Invalid GLB payload bounds",
        )
        stream.seek(base + view.get("byteOffset", 0) + offset)
        for start in range(0, num, 32768):
            batch = min(num - start, 32768)
            raw = stream.read(
                stride * batch if start + batch < num else (batch - 1) * stride + width * components
            )
            data = np.ndarray((batch, components), dtype=kind, buffer=raw, strides=(stride, width))
            _require(
                np.isfinite(data).all() and (vertex or data.max() < limit), "Invalid GLB coordinate or index"
            )
        return num

    meshes = 0
    for mesh in model["meshes"]:
        for part in mesh["primitives"]:
            _require(part.get("mode", 4) == 4 and not part.get("extensions"), "Unsupported GLB primitive")
            vertices = values(part["attributes"]["POSITION"], True)
            count = values(part["indices"], False, vertices) if "indices" in part else vertices
            _require(vertices >= 3 and count % 3 == 0, "Incomplete GLB triangles")
            meshes += 1
    _require(meshes, "Empty GLB meshes")


def _tile(path):
    size = path.stat().st_size
    with path.open("rb") as stream:
        magic = stream.read(4)
        stream.seek(0)
        if magic == b"b3dm":
            _, version, length, fj, fb, bj, bb = struct.unpack("<4s6I", stream.read(28))
            _require(version == 1 and length == size and 28 + fj + fb + bj + bb < size, "Invalid b3dm length")
            feature = _read_json(stream, fj)
            _require(feature["BATCH_LENGTH"] >= 0, "Invalid b3dm batch length")
            stream.seek(fb, 1)
            if bj:
                _read_json(stream, bj)
            stream.seek(bb, 1)
            size -= stream.tell()
        else:
            _require(magic == b"glTF", "Unsupported 3D Tiles content, expected GLB or b3dm")
        _glb(stream, size)


def tiles_check(path, root, seen, done=None):
    done = {} if done is None else done
    if path in done:
        return done[path]
    _require(path not in seen and len(seen) < 128, "Tileset cycle or excessive nesting")
    seen.add(path)
    tree = _descriptor(path)
    _require(tree["asset"]["version"] in ("1.0", "1.1"), "Unknown 3D Tiles version")
    _require(math.isfinite(tree["geometricError"]) and tree["geometricError"] >= 0, "Invalid root error")
    stack = [tree["root"]]
    count = 0
    while stack:
        node = stack.pop()
        _require(
            "implicitTiling" not in node and not ("content" in node and "contents" in node),
            "Unsupported or ambiguous tileset",
        )
        bounds = node["boundingVolume"]
        _require(
            any(
                k in bounds and len(bounds[k]) == length and all(math.isfinite(x) for x in bounds[k])
                for k, length in (("sphere", 4), ("box", 12), ("region", 6))
            ),
            "Invalid tile bounds",
        )
        _require(math.isfinite(node["geometricError"]) and node["geometricError"] >= 0, "Invalid tile error")
        if "sphere" in bounds:
            _require(bounds["sphere"][3] >= 0, "Negative tile radius")
        if "transform" in node:
            _require(
                len(node["transform"]) == 16 and all(math.isfinite(v) for v in node["transform"]),
                "Invalid tile transform",
            )
        _require(node.get("children") or node.get("content") or node.get("contents"), "Empty tile leaf")
        stack.extend(node.get("children", []))
        for item in [node["content"]] if "content" in node else node.get("contents", []):
            p = local_ref(root, path.parent, item.get("uri") or item["url"])
            if p.suffix.lower() == ".json":
                count += tiles_check(p, root, seen, done)
            else:
                _tile(p)
                count += 1
    _require(count, "No tile content")
    seen.remove(path)
    done[path] = count
    return count


def audit_export(root, dest, spec):
    dest.mkdir()
    choice = spec["driver"]
    options = spec.get("driver_options", {})
    files, errors, observations, warnings = [], [], [], []
    total = 0
    try:
        pending = [root]
        _require(root.resolve() == root, "Redirected output root")
        while pending:
            base = pending.pop()
            _regular(base)
            for file in base.iterdir():
                _regular(file)
                if file.is_dir():
                    pending.append(file)
                else:
                    files.append(file)
                    total += file.stat().st_size
        if choice == "Orthophoto/DSM":
            for key in ("Orthophoto", "DSM"):
                _require(
                    not options.get(key + ".Enabled", True)
                    or options.get(key + ".Format", "GeoTIFF") == "GeoTIFF",
                    "Independent raster auditing supports GeoTIFF only",
                )
            warnings.append("Raster role, coverage, vertical datum and requested pixel size require review")
        for f in sorted(files):
            ext = f.suffix.lower()
            if choice == "OBJ" and ext == ".obj":
                detail = obj_check(f, root)
            elif choice == "LAS" and ext in (".las", ".laz"):
                detail = _las(f, options)
            elif choice == "Orthophoto/DSM" and ext in (".tif", ".tiff"):
                detail = _tiff(f)
            elif choice == "Cesium 3D Tiles" and f.name.lower() == "tileset.json":
                detail = {"referenced_tiles": tiles_check(f, root, set())}
            elif choice == "3MX" and ext == ".3mx":
                detail = _3mx(f, root)
            elif choice == "PLY" and ext == ".ply":
                detail = _ply(f)
            else:
                continue
            observations.append({"file": f.relative_to(root).as_posix(), **detail})
        _require(observations, "No matching independently checkable artifact for " + choice)
        if spec["output_crs_policy"] == "require_layout_crs":
            _require(
                all(x.get("crs") == spec["srs"] and x.get("transform_present", True) for x in observations),
                "Requested horizontal CRS or raster transform not independently confirmed",
            )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RuntimeError,
        IndexError,
        OverflowError,
        struct.error,
        ImportError,
    ) as exc:
        errors.append(f"{type(exc).__name__}: {str(exc)[:500]}")
    except Exception as exc:  # noqa: BLE001 - third-party decoders have additional failure types
        # Native reader packages define additional exceptions. Keep the gate closed.
        errors.append(f"Decoder failure ({type(exc).__name__}): {str(exc)[:500]}")
    result = {
        "driver": choice,
        "files": len(files),
        "total_bytes": total,
        "observations": observations,
        "gate_passed": not errors,
        "review_required": True,
        "errors": errors,
        "warnings": warnings,
        "scope": "Format-specific integrity only. Geometry, coordinate accuracy and survey quality require review.",
    }
    if observations:
        crs = {record.get("crs") for record in observations}
        result["output_crs"] = next(iter(crs)) if len(crs) == 1 else None
        for source, target in (("faces", "faces"), ("textures", "decoded_textures"), ("points", "points")):
            if all(source in record for record in observations):
                result[target] = sum(record[source] for record in observations)
    g.persist(dest / "audit.json", result)
    return result


def performance(folder, diagnostics=None):
    with (folder / "performance.jsonl").open("rb") as stream:
        samples, rejected = g.read_rows(stream)
    if diagnostics is not None:
        diagnostics["invalid_samples"] = rejected
    groups = {}
    for sample in samples:
        groups.setdefault(sample["stage"], []).append(sample)
    result = {}
    for stage, rows in groups.items():
        devices = [gpu for v in rows for gpu in v["gpu"]]
        result[stage] = dict(
            samples=len(rows),
            first=rows[0]["sampled_at"],
            last=rows[-1]["sampled_at"],
            peak_cpu=max((v["cpu_percent"] for v in rows if v.get("cpu_percent") is not None), default=None),
            peak_gpu=max((v["load_percent"] for v in devices), default=None),
            vram_mib=max((v["vram_total_mib"] - v["vram_free_mib"] for v in devices), default=None),
            ram_bytes=max(
                (
                    v["ram_total_bytes"] - v["ram_available_bytes"]
                    for v in rows
                    if v["ram_available_bytes"] is not None
                ),
                default=None,
            ),
            min_disk_bytes=min(v["disk_free_bytes"] for v in rows),
        )
    return result


def archive_logs(folder, wid):
    """Publish atomically. A failed refresh preserves the last readable copy."""
    tmp = folder / ("logs-" + uuid.uuid4().hex + ".tmp")
    try:
        with zipfile.ZipFile(tmp, "x", compression=zipfile.ZIP_DEFLATED) as z:
            for prefix, base in (("workflow", folder), ("native", g.R / "runs" / wid)):
                if not base.is_dir() or base.resolve() != base:
                    continue
                for f in sorted(base.iterdir()):
                    if (
                        f.name != "engine_default_restored.log"
                        and f.is_file()
                        and f.resolve() == f
                        and f.suffix in (".jsonl", ".log", ".json")
                    ):
                        z.write(f, prefix + "/" + f.name)
        os.replace(tmp, folder / "logs.zip")
    finally:
        tmp.unlink(missing_ok=True)


def deliver(folder, state):
    from workflow import digest

    output = Path(state["spec"]["output_dir"])
    records = []
    for f in sorted(output.rglob("*")):
        if not f.is_file():
            continue
        g.scoped(str(f), output, False)
        records.append(dict(path=f.relative_to(output).as_posix(), bytes=f.stat().st_size, sha256=digest(f)))
    if not records:
        g.arm("OUTPUT_MISSING", "Empty inventory")
    inventory = folder / "inventory.json"
    g.persist(inventory, records)
    diagnostics = {}
    telemetry = performance(folder, diagnostics)
    report = {
        k: state.get(k)
        for k in (
            "id",
            "version",
            "created_at",
            "sdk",
            "spec",
            "photo_quality",
            "recommendation",
            "quality",
            "at_quality",
            "layout",
            "production",
            "at",
            "osgb",
            "artifact_check",
            "environment",
            "engine_before",
            "engine_after",
        )
    }
    report.update(
        vertical_datum="unverified",
        checkpoints=[row for row in (state.get("at_quality") or {}).get("residuals") or []
                     if row["role"] == "check"],
        inventory_sha256=digest(inventory),
        generated=g.now(),
        performance=telemetry,
        performance_diagnostics=diagnostics,
        scope="Host sampling, not exclusive process utilization. Vertical datum and absolute accuracy unverified.",
    )
    g.persist(folder / "report.json", report)
    links = [
        ("模型几何与坐标", "qa/report.html"),
        ("质检明细", "qa/audit.json"),
        ("原始影像检查", "survey/photos.json"),
        ("空三明细", "survey/at.json"),
        ("交付哈希", "inventory.json"),
        ("生产记录", "report.json"),
    ]
    menu = "".join(f'<a href="{href}">{label}</a>' for label, href in links if (folder / href).is_file())
    title = html.escape(state["spec"]["request_id"])
    audit = state["artifact_check"]
    warning = "存在待复核项" if audit.get("review_required") else "未触发结构告警"
    preview = (
        '<img src="qa/oblique.png" alt="原生成果斜视图">' if (folder / "qa/oblique.png").is_file() else ""
    )

    def show(value, decimals=None):
        if value is None:
            return "—"
        if decimals is not None:
            value = f"{value:,.{decimals}f}"
        return html.escape(str(value))

    def details(rows):
        return "<dl>" + "".join(f"<dt>{show(key)}</dt><dd>{show(value)}</dd>" for key, value in rows) + "</dl>"

    photos = state["photo_quality"]
    at = state["at_quality"]
    layout = state["layout"]
    spec = state["spec"]
    quality = state["quality"]
    count = quality["posed_main_component"]
    total = quality["photos"]
    area_unit = "m" if spec["srs"] != "local" else "模型单位"
    crs = audit.get("output_crs") or ("局部坐标" if spec["srs"] == "local" else "未核实")
    panels = [
        (
            "输入影像",
            [
                ("成功解码 / 总数", f"{photos['decoded']} / {photos['photos']}"),
                ("带 EXIF 位置", photos["gps"]),
                ("相机分组", photos["groups"]),
                ("疑似模糊", photos["blur_candidates"]),
                ("曝光异常候选", photos["exposure_candidates"]),
                ("重复 / 损坏", f"{photos['duplicates']} / {photos['corrupt']}"),
            ],
        ),
        (
            "空中三角测量",
            [
                ("主分量完整位姿", f"{count} / {total}  ·  {count / total:.2%}"),
                ("连接点", f"{at['tie_points']:,}"),
                ("重投影 RMS", show(at["rms_px"], 4) + " px"),
                ("中位误差", show(at.get("median_px"), 4) + " px"),
                ("图连通分量", at.get("components")),
                ("孤立照片", at.get("singleton_photos")),
            ],
        ),
        (
            "三维重建",
            [
                ("请求坐标系", spec["srs"]),
                ("分块方式", layout["mode"]),
                (
                    "格网边长",
                    f"{spec['tile_size']} {area_unit}" if spec["tiling"] in ("grid", "volume") else "不适用",
                ),
                ("预计单块内存", show(layout["memory_gb_per_tile"], 2) + " GB"),
                ("布局瓦片", layout["tiles"]),
                ("原生驱动", spec["driver"]),
            ],
        ),
        (
            "成果与坐标",
            [
                ("原生空间参考", crs),
                ("纹理瓦片", audit.get("geometry_tiles")),
                ("空根", len(audit.get("empty_tiles") or [])),
                ("末层三角面", show(audit.get("faces"), 0)),
                ("投影空白", audit.get("hole_count")),
                ("原始文件总量", f"{sum(r['bytes'] for r in records) / 1024**2:,.2f} MiB"),
            ],
        ),
    ]
    rows = [("高程基准", "未核实，未进行似大地水准面转换")]
    for group in report["checkpoints"]:
        rows.extend([(group["srs"] + " 检查点数", group["computed"]),
                     ("平面 RMSE (m)", group["xy_rmse_m"]), ("高程 RMSE (m)", group["z_rmse_m"])])
    if not report["checkpoints"]:
        rows.append(("检查点", "无可计算的独立检查点残差"))
    panels.append(("检查点与高程", rows))
    tables = "".join(f"<section><h2>{key}</h2>{details(rows)}</section>" for key, rows in panels)
    stages = {"IMPORT_VERIFIED": "导入后", "AT_MONITORING": "空三", "OSGB_MONITORING": "重建与导出"}
    sample_rows = "".join(
        "<tr>"
        + "".join(
            "<td>" + show(v) + "</td>"
            for v in (
                stages.get(stage, stage),
                r["samples"],
                r["peak_cpu"],
                r["peak_gpu"],
                r["vram_mib"],
                show(r["ram_bytes"] / 1024**3, 2) if r["ram_bytes"] is not None else None,
                show(r["min_disk_bytes"] / 1024**3, 2),
            )
        )
        + "</tr>"
        for stage, r in telemetry.items()
    )
    notices = "".join(f"<li>{show(v)}</li>" for v in audit.get("warnings", []))
    notices = ("<ul>" + notices + "</ul>") if notices else ""
    env = state.get("engine_after") or {}
    status = "已确认恢复" if state["environment"] == "restored" else "未接管，外部引擎"
    log = details(
        [
            ("成果目录", str(output)),
            ("原生空三", state["at"]["job"]),
            ("原生生产", state["osgb"]["job"]),
            ("工作流", state["id"]),
            ("应用与 SDK", str(state["version"]) + " / " + str(state["sdk"])),
            ("引擎环境", status),
            ("默认队列在线引擎", env.get("original_live_engines")),
            ("私有队列在线引擎", env.get("private_live_engines")),
            ("交付清单 SHA-256", report["inventory_sha256"]),
        ]
    )
    page = f"""<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} · CC-MCP</title>
<style>*{{box-sizing:border-box}}body{{max-width:1120px;margin:4vh auto;padding:0 4%;font:15px/1.65 'Microsoft YaHei',sans-serif;color:#122e40;font-variant-numeric:tabular-nums}}
header{{display:flex;justify-content:space-between;flex-wrap:wrap;align-items:center;border-bottom:2px solid #17405a;padding-bottom:12px}}
header b{{letter-spacing:2px}}h1{{font-size:24px;overflow-wrap:anywhere}}h2{{font-size:18px;margin:24px 0 8px}}
nav{{display:flex;gap:14px;flex-wrap:wrap}}a{{color:#006c70}}img,table{{width:100%}}img{{margin-top:24px;max-height:62vh;object-fit:contain;background:#eef3f5}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,350px),1fr));column-gap:32px}}
dl{{display:grid;grid-template-columns:minmax(115px,36%) 1fr;margin:0}}dt,dd,td,th{{padding:6px 0;margin:0;border-bottom:1px solid #dce5e9;overflow-wrap:anywhere;vertical-align:top}}dt,small{{color:#466274}}dd{{font-weight:600}}
table{{font-size:13px;text-align:right;border-collapse:collapse}}th:first-child,td:first-child{{text-align:left}}.scroll{{overflow:auto}}ul{{padding:12px 20px 12px 32px;background:#fff6e4;border-left:3px solid #ba7911}}
@media print{{section,tr,img{{break-inside:avoid}}nav{{display:none}}body{{font-size:11px}}}}</style>
<body><header><b>CC-MCP</b><small>生产质检报告 · {show(report["generated"])}</small></header>
<h1>{title}</h1><p>{len(records)} 个成果文件 · {warning} · {show(status)}</p>
<nav>{menu}</nav>{notices}{preview}<div class="grid">{tables}</div>
<p>“—”表示没有可用观测。高程基准及测量级绝对精度未经独立验证。投影空白需结合成果边界和地物遮挡复查。</p>
<h2>工作站资源抽样</h2><div class="scroll"><table><thead><tr><th>阶段</th><th>样本</th><th>CPU 峰值 %</th><th>GPU 峰值 %</th><th>显存峰值 MiB</th><th>内存峰值 GiB</th><th>最少可用磁盘 GiB</th></tr></thead><tbody>{sample_rows}</tbody></table></div>
<small>整机定时采样，含其他进程。峰值只覆盖实际采样时刻。损坏且未计入的记录共 {diagnostics["invalid_samples"]} 条。</small><h2>运行与交付记录</h2>{log}</body></html>"""
    (folder / "report.html").write_text(page, encoding="utf8")
    archive_logs(folder, state["id"])
    return dict(
        model=str(output),
        files=len(records),
        report=str(folder / "report.html"),
        inventory=str(inventory),
        logs=str(folder / "logs.zip"),
    )
